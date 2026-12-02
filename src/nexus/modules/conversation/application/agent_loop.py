"""有界工具调用循环（G1）。

**为什么是"有界"而不是"让 agent 自由发挥"**：

* 每轮工具往返都是一次真实模型调用，成本与延迟线性增长。本项目的回复链路
  已经有共情评估 + 抽取，再放开轮次会把 p50 拖到真人等着看"正在输入"的地步；
* 到上限**必须收尾**，不能无限要工具。收尾时把 ``tools`` 拿掉再问一次，
  模型就只能用它已经拿到的资料作答——这比"报错丢弃"好，也比"继续要工具"稳；
* 工具失败**不中断**：失败结果也回填给模型，让它自己决定怎么答
  （工具是增强项，坏了最多答得笨一点）。

**成本必须并账**：每次往返的 usage 累加进最终结果，调用方再并进 ``draft.usage``。
项目已有教训——旁路模型调用不并进去，``cost_micro_usd`` 会系统性少算一整趟。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace

import structlog

from nexus.modules.conversation.application.memory_tools import (
    MEMORY_TOOL_SPECS,
    MemoryToolRunner,
    ToolContext,
)
from nexus.shared.application.llm import (
    LlmMessage,
    LlmRequest,
    LlmResponse,
    LlmRole,
    LlmUsage,
    ToolSpec,
)
from nexus.shared.application.tracing import Tracer, observe_span

_log = structlog.get_logger(__name__)


@dataclass(frozen=True, kw_only=True)
class AgentLoopConfig:
    enabled: bool = False
    """默认关。关掉时行为与"没有工具"逐字一致——这是回滚开关。"""

    max_rounds: int = 2
    """最多几轮工具。第 2 轮之后再要工具就强制收尾。"""

    max_tools_per_round: int = 3
    """单轮最多执行几个工具。模型有时会一口气要五个，挡掉多余的。"""


@dataclass(frozen=True, kw_only=True)
class ToolOutcome:
    """一次工具调用的结果。

    ``payload`` 是回填给模型的那段文字原文（含"以下是查询结果"包装）。
    它在这里被保留下来不是为了审计，而是为了**出站检验**：
    工具回了原文、模型却凭记忆复述，只有拿原文去比才能发现。
    """

    name: str
    arguments: str = ""
    payload: str = ""


@dataclass(frozen=True, kw_only=True)
class AgentLoopResult:
    response: LlmResponse
    tool_names: tuple[str, ...] = ()
    outcomes: tuple[ToolOutcome, ...] = ()
    """每次工具调用的详细结果（顺序同调用）。"""
    rounds: int = 0
    usage: LlmUsage = field(default_factory=LlmUsage)
    """**含工具往返在内的总用量。** 调用方必须并进 ``draft.usage``。"""


def _sum_usage(base: LlmUsage, extra: LlmUsage) -> LlmUsage:
    return LlmUsage(
        input_tokens=base.input_tokens + extra.input_tokens,
        cached_tokens=base.cached_tokens + extra.cached_tokens,
        output_tokens=base.output_tokens + extra.output_tokens,
    )


class MemoryAgentLoop:
    """把"模型要工具 → 执行 → 回填"做成一个有界循环。"""

    def __init__(
        self,
        *,
        llm: object,
        runner: MemoryToolRunner,
        config: AgentLoopConfig | None = None,
        tools: tuple[ToolSpec, ...] = MEMORY_TOOL_SPECS,
        tracer: Tracer | None = None,
    ) -> None:
        self._llm = llm
        self._runner = runner
        self._config = config or AgentLoopConfig()
        self._tools = tools
        self._tracer = tracer

    @property
    def enabled(self) -> bool:
        return self._config.enabled and bool(self._tools)

    async def group_relationship(self, ctx: ToolContext, args: dict[str, str]) -> ToolOutcome:
        tool = "recent_acquaintances"
        arguments = json.dumps(args, ensure_ascii=False)
        return ToolOutcome(
            name=tool, arguments=arguments, payload=await self._runner.run(tool, ctx, arguments)
        )

    async def complete(self, request: LlmRequest, ctx: ToolContext) -> AgentLoopResult:
        """带工具的调用。返回**最终**那条响应与累计用量。

        ``LlmCallError`` 原样抛给调用方——失败语义（可重试与否）由上游决定，
        这里不替它判断。
        """
        if not self.enabled:
            response = await self._complete(request)
            return AgentLoopResult(response=response, usage=response.usage)

        working = replace(request, tools=self._tools, tool_choice="auto", json_mode=False)
        usage = LlmUsage()
        names: list[str] = []
        outcomes: list[ToolOutcome] = []
        rounds = 0

        while rounds < self._config.max_rounds:
            response = await self._complete(working)
            usage = _sum_usage(usage, response.usage)
            rounds += 1
            if not response.tool_calls:
                if response.text.strip():
                    if _needs_json(request) and not _is_json(response.text):
                        # 探索轮关掉了 json_mode，模型可能直接说人话。
                        # 调用方要的是可直接发出去的 JSON，所以补一次受约束的收尾，
                        # 把这段正文带上（它也常常已经是对的，只是缺约束）。
                        return await self._finalise(
                            working, response, usage, names, outcomes, rounds
                        )
                    return AgentLoopResult(
                        response=response,
                        tool_names=tuple(names),
                        outcomes=tuple(outcomes),
                        rounds=rounds,
                        usage=usage,
                    )
                # **空正文 + 零 tool_calls = 这个模型没吃到工具**（实测
                # deepseek-flash 在 tools + json_object 并存时会返回空 content）。
                # 不能把它当结果返回：上游会判成"空输出"重试，重试还是空。
                # 退回纯 JSON 单轮——少一次工具调用，好过整条回复丢掉。
                _log.warning(
                    "agent_loop.tools_unsupported",
                    conversation_hint=ctx.conversation_id,
                    tools=self._tools and len(self._tools),
                )
                fallback = await self._complete(
                    replace(request, tools=(), tool_choice="none", json_mode=True)
                )
                return AgentLoopResult(
                    response=fallback,
                    tool_names=(),
                    outcomes=(),
                    rounds=rounds + 1,
                    usage=_sum_usage(usage, fallback.usage),
                )

            calls = tuple(response.tool_calls)[: self._config.max_tools_per_round]
            messages = list(working.messages)
            messages.append(
                LlmMessage(role=LlmRole.ASSISTANT, content=response.text, tool_calls=calls)
            )
            for call in calls:
                with observe_span(
                    self._tracer,
                    f"conversation.tool.{call.name}",
                    {"tool": call.name, "call_id": call.call_id},
                ):
                    result = await self._runner.run(call.name, ctx, call.arguments)
                names.append(call.name)
                outcomes.append(
                    ToolOutcome(name=call.name, arguments=call.arguments, payload=result)
                )
                messages.append(
                    LlmMessage(role=LlmRole.TOOL, content=result, tool_call_id=call.call_id)
                )
            working = replace(working, messages=tuple(messages))

        # 到上限：拿掉 tools、回到 JSON 模式再问一次，逼它用已有资料作答。
        # **必须同时把 json_mode 打开**：这一轮要的是一条能直接发的回复，
        # 而探索轮是关掉 json_mode 的（见上面的说明）。
        _log.warning(
            "agent_loop.round_limit",
            rounds=rounds,
            tools=names,
            message_hint=ctx.conversation_id,
        )
        final = replace(working, tools=(), tool_choice="none", json_mode=True)
        response = await self._complete(final)
        usage = _sum_usage(usage, response.usage)
        return AgentLoopResult(
            response=response,
            tool_names=tuple(names),
            outcomes=tuple(outcomes),
            rounds=rounds + 1,
            usage=usage,
        )

    async def _complete(self, request: LlmRequest) -> LlmResponse:
        return await self._llm.complete(request)  # type: ignore[attr-defined,no-any-return]

    async def _finalise(
        self,
        working: LlmRequest,
        draft: LlmResponse,
        usage: LlmUsage,
        names: list[str],
        outcomes: list[ToolOutcome],
        rounds: int,
    ) -> AgentLoopResult:
        """把"说人话"的那一轮收成一个受 JSON 约束的回复。

        探索轮刻意关掉 ``json_mode``（否则模型不会发 tool_call），代价是它可能
        直接说一段人话。调用方解析的是 JSON，所以这里补一次带约束的收尾——
        **只在正文不是合法 JSON 时才补**，正常的 JSON 回复零额外调用。
        """
        request = replace(
            working,
            messages=(
                *working.messages,
                LlmMessage(role=LlmRole.ASSISTANT, content=draft.text),
                LlmMessage(
                    role=LlmRole.USER,
                    content="把你刚才那句话按要求的 JSON 格式重说一遍，不要加别的内容。",
                ),
            ),
            tools=(),
            tool_choice="none",
            json_mode=True,
        )
        final = await self._complete(request)
        return AgentLoopResult(
            response=final,
            tool_names=tuple(names),
            outcomes=tuple(outcomes),
            rounds=rounds + 1,
            usage=_sum_usage(usage, final.usage),
        )


def _needs_json(request: LlmRequest) -> bool:
    return bool(request.json_mode)


def _is_json(text: str) -> bool:
    """正文是不是一段合法 JSON 对象。解析失败只当"不是"，不抛。"""
    body = text.strip()
    if not body.startswith("{"):
        return False
    try:
        json.loads(body)
    except ValueError:
        return False
    return True


__all__ = [
    "AgentLoopConfig",
    "AgentLoopResult",
    "MemoryAgentLoop",
    "ToolOutcome",
]
