from __future__ import annotations

from nexus.modules.conversation.application.nudge_expression import NudgeExpressionGenerator
from nexus.shared.application.llm import (
    LlmCallError,
    LlmRequest,
    LlmResponse,
    LlmUsage,
)


class FakeLlm:
    def __init__(self, outcome: LlmResponse | Exception) -> None:
        self.outcome = outcome
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


async def test_nudge_expression_generates_bounded_text() -> None:
    llm = FakeLlm(
        LlmResponse(text="别急，我在看你刚那句呢", model="deepseek-flash", usage=LlmUsage())
    )
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")
    result = await generator.express(history="对方: 这个报错是啥意思", persona="鲸鱼")
    assert result.status == "generated"
    assert "报错" in llm.requests[0].messages[1].content
    assert result.text == "别急，我在看你刚那句呢"


async def test_nudge_expression_rejects_disallowed_or_long_text() -> None:
    llm = FakeLlm(
        LlmResponse(
            text="这个要收费哦，先发红包再说吧，另外你刚才那句我晚点回你可以吗",
            model="deepseek-flash",
            usage=LlmUsage(),
        )
    )
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")
    result = await generator.express(history="对方: 在吗", persona="鲸鱼")
    assert result.status == "validation_fallback"
    assert result.text == "嗯，我在听。"


async def test_nudge_expression_handles_provider_failure() -> None:
    llm = FakeLlm(LlmCallError("timeout", retryable=True))
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")
    result = await generator.express(history="对方: 你在吗", persona="鲸鱼")
    assert result.status == "provider_fallback"
    assert result.text == "嗯，我在听。"


async def test_nudge_expression_uses_no_context_fallback() -> None:
    llm = FakeLlm(LlmResponse(text="unused", model="deepseek-flash", usage=LlmUsage()))
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")
    result = await generator.express(history="   ", persona="鲸鱼")
    assert result.status == "no_context"
    assert result.text == "嗯，怎么啦？"
    assert llm.requests == []


async def test_nudge_expression_redacts_history_before_truncating() -> None:
    llm = FakeLlm(LlmResponse(text="我听着呢", model="deepseek-flash", usage=LlmUsage()))
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")
    phone = "13800138000"

    await generator.express(history=phone + "x" * 1590, persona="鲸鱼")

    prompt = llm.requests[0].messages[1].content
    assert phone not in prompt
    assert phone[1:] not in prompt
    assert "«已隐去»" in prompt
    assert len(prompt) <= 1600


async def test_nudge_expression_redacts_persona_and_rejects_sensitive_output() -> None:
    email = "sample@example.com"
    llm = FakeLlm(LlmResponse(text=f"你刚提到 {email}", model="deepseek-flash", usage=LlmUsage()))
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")

    result = await generator.express(history="对方：在吗", persona=f"鲸鱼，邮箱 {email}")

    assert email not in llm.requests[0].messages[0].content
    assert result.status == "validation_fallback"
    assert email not in result.text
