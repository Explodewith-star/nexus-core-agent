"""记忆工具循环的"能不能真的调起来"。

这一组守的是一条实测教训：工具下发了两天，`audit.tool_calls` 一直是空数组。
两层原因都在这里钉住：

* **json_mode 与 tools 不能并存**：探索轮必须关掉 json_mode，否则模型被强制
  输出 JSON，不会发 tool_call（实测 deepseek-flash 在这种情况下直接返回空 content）。
* **空正文 + 零 tool_calls 必须识别成"模型没吃到工具"**并退回纯 JSON 单轮，
  否则上游会判成"空输出"反复重试，最后仍是一条都发不出去。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from nexus.modules.conversation.application.agent_loop import AgentLoopConfig, MemoryAgentLoop
from nexus.modules.conversation.application.memory_tools import ToolContext
from nexus.shared.application.llm import (
    LlmMessage,
    LlmRequest,
    LlmResponse,
    LlmRole,
    LlmUsage,
    ToolCall,
    ToolSpec,
)

NOW = datetime(2026, 11, 24, 18, 0, tzinfo=UTC)
USAGE = LlmUsage(input_tokens=100, output_tokens=10)
TOOL = ToolSpec(
    name="who_is",
    description="查某个称呼指的是谁",
    parameters={"type": "object", "properties": {"alias": {"type": "string"}}},
)


def request() -> LlmRequest:
    return LlmRequest(
        model="deepseek-flash",
        messages=(
            LlmMessage(role=LlmRole.SYSTEM, content="输出 JSON"),
            LlmMessage(role=LlmRole.USER, content="少萝是谁"),
        ),
        temperature=0.2,
        max_output_tokens=200,
        json_mode=True,
    )


def ctx() -> ToolContext:
    return ToolContext(
        tenant_id="t1",
        channel_instance_id="wx-1",
        conversation_id="c1",
        asker_channel_user_id="u1",
        direct=True,
        now=NOW,
        agent_id="agent",
    )


class FakeLlm:
    """按顺序吐出预设响应，同时记下每次请求。"""

    def __init__(self, *responses: LlmResponse) -> None:
        self._responses = list(responses)
        self.requests: list[LlmRequest] = []

    async def complete(self, req: LlmRequest) -> LlmResponse:
        self.requests.append(req)
        return self._responses.pop(0)


def reply(text: str = '{"reply": "茶云啊"}') -> LlmResponse:
    return LlmResponse(text=text, model="deepseek-flash", usage=USAGE, latency_ms=10)


def tool_call(name: str = "who_is") -> LlmResponse:
    return LlmResponse(
        text="",
        model="deepseek-flash",
        usage=USAGE,
        latency_ms=10,
        tool_calls=(ToolCall(call_id="c-1", name=name, arguments='{"alias": "少萝"}'),),
    )


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def run(self, name: str, _ctx: ToolContext, arguments: str) -> str:
        self.calls.append((name, arguments))
        return '{"found": true, "name": "茶云"}'


def loop(llm: Any, runner: Any, *, enabled: bool = True, rounds: int = 2) -> MemoryAgentLoop:
    return MemoryAgentLoop(
        llm=llm,
        runner=runner,
        config=AgentLoopConfig(enabled=enabled, max_rounds=rounds),
        tools=(TOOL,),
    )


async def test_exploration_round_turns_json_mode_off() -> None:
    """工具轮必须关掉 json_mode——否则模型被强制输出 JSON，永不发 tool_call。"""
    llm = FakeLlm(reply())
    runner = FakeRunner()

    await loop(llm, runner).complete(request(), ctx())

    sent = llm.requests[0]
    assert sent.json_mode is False
    assert [spec.name for spec in sent.tools or ()] == ["who_is"]
    assert sent.tool_choice == "auto"


async def test_tool_result_is_fed_back_and_final_round_restores_json_mode() -> None:
    """工具执行完，收尾轮要回到 JSON 模式——那一轮的输出是直接要发的话。"""
    llm = FakeLlm(tool_call(), reply())
    runner = FakeRunner()

    result = await loop(llm, runner).complete(request(), ctx())

    assert runner.calls == [("who_is", '{"alias": "少萝"}')]
    assert result.tool_names == ("who_is",)
    assert llm.requests[1].json_mode is False, "回填工具结果的那一轮仍带 tools"
    assert llm.requests[1].tools, "这一轮还得让模型能继续要工具"
    # 模型第二轮给了正文 → 直接采用，不再追加调用
    assert result.response.text == '{"reply": "茶云啊"}'


async def test_round_limit_forces_a_json_final_answer() -> None:
    """到轮数上限要收尾：拿掉 tools、**把 json_mode 打开**。"""
    llm = FakeLlm(tool_call(), tool_call(), reply())
    runner = FakeRunner()

    result = await loop(llm, runner, rounds=2).complete(request(), ctx())

    final = llm.requests[-1]
    assert final.tools in ((), None)
    assert final.json_mode is True
    assert final.tool_choice == "none"
    assert result.rounds == 3


async def test_empty_text_without_tool_calls_falls_back_to_plain_json() -> None:
    """模型没吃到工具（空正文 + 零 tool_calls）→ 退回纯 JSON 单轮，不要报空输出。

    实测 deepseek-flash 在 tools + json_object 并存时就返回空 content；
    若把它当结果返回，上游会判 ``empty_completion`` 重试，重试还是空。
    """
    empty = LlmResponse(text="", model="deepseek-flash", usage=USAGE, latency_ms=10)
    llm = FakeLlm(empty, reply())
    runner = FakeRunner()

    result = await loop(llm, runner).complete(request(), ctx())

    assert result.response.text == '{"reply": "茶云啊"}'
    fallback = llm.requests[-1]
    assert fallback.tools in ((), None)
    assert fallback.json_mode is True
    assert result.tool_names == ()


async def test_prose_answer_is_re_finalised_into_json() -> None:
    """探索轮关了 json_mode，模型可能直接说人话——调用方要的是 JSON。

    只在正文不是合法 JSON 时补一次约束收尾，正常的 JSON 回复零额外调用。
    """
    prose = LlmResponse(text="茶云啊，我认识。", model="deepseek-flash", usage=USAGE, latency_ms=10)
    llm = FakeLlm(prose, reply())
    runner = FakeRunner()

    result = await loop(llm, runner).complete(request(), ctx())

    assert result.response.text.startswith("{")
    assert llm.requests[-1].json_mode is True
    assert llm.requests[-1].tools in ((), None)


async def test_json_answer_costs_no_extra_call() -> None:
    """模型照要求给了 JSON 就别再补一次——每次回复多一次调用是纯浪费。"""
    llm = FakeLlm(reply())
    runner = FakeRunner()

    result = await loop(llm, runner).complete(request(), ctx())

    assert len(llm.requests) == 1
    assert result.rounds == 1


async def test_disabled_loop_sends_the_request_untouched() -> None:
    """关掉工具时请求必须逐字不变——这是回滚开关。"""
    llm = FakeLlm(reply())
    runner = FakeRunner()

    await loop(llm, runner, enabled=False).complete(request(), ctx())

    sent = llm.requests[0]
    assert sent.tools in ((), None)
    assert sent.json_mode is True
    assert runner.calls == []


@pytest.mark.parametrize("tool_name", ["who_is", "recall_quote"])
async def test_tool_names_are_recorded_for_audit(tool_name: str) -> None:
    llm = FakeLlm(tool_call(tool_name), reply())
    runner = FakeRunner()

    result = await loop(llm, runner).complete(request(), ctx())

    assert result.tool_names == (tool_name,)
    assert result.outcomes[0].payload.startswith("{")
