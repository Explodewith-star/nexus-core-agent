"""回复前共情评估的单测。

两条底线必须守住：
1. **不抛异常**——它坏了不能让回复发不出去；
2. **闭集**——模型给的标签不能原样流进提示词。
"""

from __future__ import annotations

import json

from nexus.modules.conversation.application.empathy import EmpathyRead, EmpathyReader
from nexus.shared.application.llm import (
    LlmCallError,
    LlmRequest,
    LlmResponse,
    LlmUsage,
)

USAGE = LlmUsage(input_tokens=120, output_tokens=20)


class FakeLlm:
    def __init__(self, outcome: str | Exception) -> None:
        self._outcome = outcome
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return LlmResponse(
            text=self._outcome,
            model=request.model,
            usage=USAGE,
            finish_reason="stop",
            latency_ms=12,
        )


def reader(outcome: str | Exception) -> EmpathyReader:
    return EmpathyReader(FakeLlm(outcome), model="deepseek-flash")


async def test_reads_tone_and_hints() -> None:
    llm = FakeLlm(
        json.dumps(
            {"tone": "sad", "need": "有人接住情绪", "avoid": "讲道理"},
            ensure_ascii=False,
        )
    )
    result = await EmpathyReader(llm, model="deepseek-flash").read(text="最近绷太紧了")

    assert result is not None
    assert result.tone == "sad"
    assert result.need == "有人接住情绪"
    assert result.avoid == "讲道理"
    assert result.usage == USAGE


async def test_unknown_tone_falls_back_to_neutral() -> None:
    """闭集之外的标签不能流进提示词。"""
    result = await reader(json.dumps({"tone": "sarcastic_v2", "need": ""})).read(text="在吗")

    assert result is not None
    assert result.tone == "neutral"
    assert result.render() == ""


async def test_llm_failure_returns_none() -> None:
    """共情是增强项：调用失败必须无声，主链路照常生成。"""
    result = await reader(LlmCallError("boom", retryable=True)).read(text="最近好累")

    assert result is None


async def test_unparsable_output_is_not_fatal() -> None:
    result = await reader("这不是 JSON").read(text="最近好累")

    assert result is not None
    assert result.error == "unparsable"
    assert result.render() == ""


async def test_empty_text_skips_the_call() -> None:
    llm = FakeLlm(json.dumps({"tone": "sad"}))
    result = await EmpathyReader(llm, model="deepseek-flash").read(text="   ")

    assert result is None
    assert llm.requests == []


async def test_neutral_with_hints_still_renders() -> None:
    """neutral 但给了 need/avoid 时仍要注入——拿不准也常常知道"该怎么做"。"""
    result = await reader(
        json.dumps({"tone": "neutral", "need": "给个具体解法", "avoid": ""}, ensure_ascii=False)
    ).read(text="这个报错怎么修")

    assert result is not None
    assert "给个具体解法" in result.render()


def test_render_avoids_duplicated_negation() -> None:
    """模型偶尔把「别」写进 avoid，渲染时不能再加一个。"""
    read = EmpathyRead(tone="angry", need="", avoid="别讲道理")

    assert "别别" not in read.render()
    assert "别讲道理" in read.render()
