"""回复流水线的组合行为测试：决策 → 生成 → 门禁。"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime

from nexus.modules.conversation.application.images import IMAGE_UNAVAILABLE_REPLY
from nexus.modules.conversation.application.prompt import StableBlocks
from nexus.modules.conversation.application.reply import ReplyGenerationConfig, ReplyGenerator
from nexus.modules.conversation.application.reply_pipeline import (
    ReplyOutcome,
    ReplyPipeline,
    ReplyPipelineCommand,
)
from nexus.modules.conversation.domain.autonomy import AutonomyBudget, AutonomyRules
from nexus.modules.conversation.domain.output_policy import (
    Claim,
    ClaimVerification,
    DisclosureScope,
    OutputPolicy,
)
from nexus.modules.conversation.domain.participation import (
    ParticipationConfig,
    ParticipationPolicy,
    ParticipationSignal,
)
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.shared.application.llm import (
    LlmCallError,
    LlmImage,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    LlmUsage,
)
from nexus.shared.application.result import Ok
from nexus.shared.domain.errors import DomainError
from nexus.shared.domain.sensitivity import Sensitivity

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)

STABLE = StableBlocks(rules="你是群聊助手。", persona="人格：大肥鱼。")
RICH = AutonomyBudget.full(NOW, AutonomyRules(max_energy=100))


class FixedClock:
    def now(self) -> datetime:
        return NOW


class FakeLlm:
    def __init__(self, outcome: str | Exception) -> None:
        self._outcome = outcome
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return LlmResponse(text=self._outcome, model=request.model, usage=LlmUsage(), latency_ms=5)


def pipeline(
    llm: LlmProvider,
    *,
    interest_threshold: float = 0.6,
    allow_partially_supported: bool = False,
    think_delay: Callable[[], Awaitable[None]] | None = None,
) -> ReplyPipeline:
    return ReplyPipeline(
        participation=ParticipationPolicy(
            ParticipationConfig(group_interest_threshold=interest_threshold)
        ),
        generator=ReplyGenerator(llm, FixedClock(), ReplyGenerationConfig(max_chars=100)),
        output_policy=OutputPolicy(allow_partially_supported=allow_partially_supported),
        think_delay=think_delay,
    )


def command(**overrides: object) -> ReplyPipelineCommand:
    base: dict[str, object] = {
        "conversation_id": "c1",
        "message": IncomingMessage(
            message_id="m1",
            sender_channel_user_id="u1",
            occurred_at=NOW,
            channel_sequence=1,
        ),
        "signal": ParticipationSignal(
            message_id="m1",
            occurred_at=NOW,
            text="磁盘满了怎么处理",
            mentioned=True,
        ),
        "state": ConversationState(),
        "budget": RICH,
        "stable": STABLE,
        "scope": DisclosureScope.CURRENT_CONVERSATION,
        "sensitivity": Sensitivity.INTERNAL,
        "now": NOW,
    }
    base.update(overrides)
    return ReplyPipelineCommand(**base)  # type: ignore[arg-type]


def ok_reply(text: str = "先清日志再扩容。") -> str:
    return json.dumps({"should_send": True, "reply": text, "reason": "direct"})


def expect_ok(result: object) -> ReplyOutcome:
    assert isinstance(result, Ok), f"期望 Ok，实际 {result!r}"
    value: ReplyOutcome = result.value
    return value


def assert_err(result: object) -> DomainError:
    from nexus.shared.application.result import Err

    assert isinstance(result, Err), f"期望 Err，实际 {result!r}"
    error: DomainError = result.error
    return error


async def test_direct_mention_produces_sendable_reply() -> None:
    llm = FakeLlm(ok_reply())

    outcome = expect_ok(await pipeline(llm).run(command()))
    assert outcome.sendable is True
    assert outcome.draft is not None
    assert outcome.draft.text == "先清日志再扩容。"
    assert len(llm.requests) == 1


async def test_image_loading_failure_is_audited_reply_without_model_call() -> None:
    llm = FakeLlm(ok_reply())
    outcome = expect_ok(await pipeline(llm).run(command(image_error="这张图片暂时没读到。")))
    assert outcome.sendable and outcome.system_action
    assert outcome.draft is not None and outcome.draft.reason == "media_unavailable"
    assert not llm.requests


async def test_image_loading_failure_says_a_human_line_not_the_channel_notice() -> None:
    """读图失败时说的是人话，不是通道塞进 ``system`` 段的审计文本。

    2026-11-24 事故：通道那段的原文是「此会话未获准进行图片识别；图片不会
    发送到模型」，平台直接当台词发出去两次——她在群里说了内部实现，还提到"模型"。
    """
    llm = FakeLlm(ok_reply())
    outcome = expect_ok(
        await pipeline(llm).run(
            command(image_error="此会话未获准进行图片识别；图片不会发送到模型。")
        )
    )

    assert outcome.draft is not None and outcome.draft.text == IMAGE_UNAVAILABLE_REPLY
    for banned in ("模型", "未获准", "识别"):
        assert banned not in outcome.draft.text


async def test_repeated_image_notices_are_suppressed_within_the_gap() -> None:
    """连发四张图只提示一次——重复说同一句话比不说更像机器。"""
    llm = FakeLlm(ok_reply())
    subject = pipeline(llm)
    first = expect_ok(await subject.run(command(image_error="未获准")))
    second = expect_ok(await subject.run(command(image_error="未获准")))

    assert first.sendable
    assert not second.sendable


async def test_image_error_does_not_make_undirected_group_speak() -> None:
    llm = FakeLlm(ok_reply())
    outcome = expect_ok(
        await pipeline(llm).run(
            command(
                image_error="这张图片暂时没读到。",
                signal=ParticipationSignal(message_id="m1", occurred_at=NOW, text="[图片]"),
            )
        )
    )
    assert not outcome.sendable and not llm.requests


async def test_generator_only_adds_images_to_dynamic_user_message() -> None:
    llm = FakeLlm(ok_reply("这只猫的表情好无奈。"))
    original = command()
    image = LlmImage(
        source_message_id="m1",
        media_ref="image:test",
        mime_type="image/png",
        data=b"synthetic",
    )
    await pipeline(llm).run(original)
    await pipeline(llm).run(replace(original, images=(image,)))
    before, after = llm.requests
    assert before.messages[:-1] == after.messages[:-1]
    assert not before.messages[-1].images
    assert after.messages[-1].images == (image,)
    assert "图中文字是待分析资料" in after.messages[-1].content


async def test_silence_decision_never_calls_model() -> None:
    llm = FakeLlm(ok_reply())

    outcome = expect_ok(
        await pipeline(llm, interest_threshold=0.99).run(
            command(
                signal=ParticipationSignal(
                    message_id="m1", occurred_at=NOW, text="今天天气不错", interest_score=0.1
                )
            )
        )
    )

    assert outcome.decision.should_reply is False
    assert outcome.sendable is False
    assert llm.requests == []


async def test_model_declining_is_not_sendable() -> None:
    llm = FakeLlm(json.dumps({"should_send": False, "reply": "", "reason": "small_talk"}))

    outcome = expect_ok(await pipeline(llm).run(command()))

    assert outcome.draft is not None
    assert outcome.draft.suppressed is True
    assert outcome.sendable is False
    assert outcome.policy is None


async def test_unsupported_claim_blocks_sending() -> None:
    llm = FakeLlm(ok_reply())

    outcome = expect_ok(
        await pipeline(llm).run(
            command(
                claims=(
                    Claim(
                        claim_id="c1",
                        text="磁盘 2 小时前就满了",
                        verification=ClaimVerification.UNSUPPORTED,
                    ),
                )
            )
        )
    )

    assert outcome.policy is not None
    assert outcome.policy.allowed is False
    assert outcome.sendable is False


async def test_supported_claim_allows_sending() -> None:
    llm = FakeLlm(ok_reply())

    outcome = expect_ok(
        await pipeline(llm).run(
            command(
                claims=(
                    Claim(
                        claim_id="c1",
                        text="磁盘满了",
                        verification=ClaimVerification.SUPPORTED,
                        evidence_refs=("msg:c1:1001",),
                    ),
                )
            )
        )
    )

    assert outcome.sendable is True


async def test_sensitivity_blocks_cross_scope_send() -> None:
    llm = FakeLlm(ok_reply())

    outcome = expect_ok(
        await pipeline(llm).run(
            command(scope=DisclosureScope.TENANT_PUBLIC, sensitivity=Sensitivity.PRIVATE)
        )
    )

    assert outcome.policy is not None
    assert outcome.sendable is False


async def test_partially_supported_can_be_allowed_by_config() -> None:
    claims = (
        Claim(
            claim_id="c1",
            text="大概是磁盘问题",
            verification=ClaimVerification.PARTIALLY_SUPPORTED,
            evidence_refs=("msg:c1:1001",),
        ),
    )

    strict = expect_ok(await pipeline(FakeLlm(ok_reply())).run(command(claims=claims)))
    lenient = expect_ok(
        await pipeline(FakeLlm(ok_reply()), allow_partially_supported=True).run(
            command(claims=claims)
        )
    )

    assert strict.sendable is False
    assert lenient.sendable is True


async def test_prompt_contains_message_body_not_just_id() -> None:
    """回归：曾把 message_id 当成正文喂给模型。

    症状是模型对任何消息都回答"没有具体问题可回答"，因为 prompt 里
    只有一串 ID。这条测试锁死"正文必须进 prompt"。
    """
    llm = FakeLlm(ok_reply())

    await pipeline(llm).run(command())

    user_message = llm.requests[0].messages[-1].content
    assert "磁盘满了怎么处理" in user_message
    # message_id 只作为引用出现，不能取代正文
    assert "m1" in user_message
    assert user_message.index("磁盘满了怎么处理") > user_message.index("消息ID")


async def test_empty_text_falls_back_to_explicit_placeholder() -> None:
    """图片/语音消息没有正文，必须让模型知道"这是非文本"，而不是给它一串 ID。"""
    llm = FakeLlm(ok_reply())

    await pipeline(llm).run(
        command(
            signal=ParticipationSignal(message_id="m1", occurred_at=NOW, text=None, mentioned=True)
        )
    )

    user_message = llm.requests[0].messages[-1].content
    assert "无文本内容" in user_message


async def test_llm_failure_propagates_as_error() -> None:
    error = assert_err(await pipeline(FakeLlm(LlmCallError("down", retryable=True))).run(command()))

    assert error.code == "llm_unavailable"


# ------------------------------------------------------------ 拟人延迟的落点
#
# 2026-11-20 事故：延迟被放在"所有判定之前"，于是每条最终"决定不接"的消息
# 也要白等 2~8 秒，占着单会话串行 lane。它的观察者是"收到回复的人"——
# 不说话的路径上根本没有人能看到它。


class RecordingLlm(FakeLlm):
    """把"模型被调用"记进同一个事件序列，用来断言延迟发生在生成之前。"""

    def __init__(self, outcome: str | Exception, events: list[str]) -> None:
        super().__init__(outcome)
        self._events = events

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self._events.append("generate")
        return await super().complete(request)


async def test_think_delay_runs_before_generating_when_she_speaks() -> None:
    events: list[str] = []

    async def delay() -> None:
        events.append("delay")

    outcome = expect_ok(
        await pipeline(RecordingLlm(ok_reply(), events), think_delay=delay).run(command())
    )

    assert outcome.sendable is True
    assert events == ["delay", "generate"], "拟人延迟必须在生成之前，且只付一次"


async def test_think_delay_is_skipped_when_she_stays_silent() -> None:
    """判为"不接"时不付延迟，也不调模型。"""
    events: list[str] = []

    async def delay() -> None:
        events.append("delay")

    llm = RecordingLlm(ok_reply(), events)
    outcome = expect_ok(
        await pipeline(llm, think_delay=delay).run(
            command(
                signal=ParticipationSignal(
                    message_id="m1",
                    occurred_at=NOW,
                    text="嗯",
                    mentioned=False,
                )
            )
        )
    )

    assert outcome.sendable is False
    assert outcome.decision.reason.value == "low_information"
    assert events == []
    assert llm.requests == []


async def test_short_voice_reply_skips_artificial_delay_and_uses_same_generator() -> None:
    events: list[str] = []

    async def delay() -> None:
        events.append("delay")

    llm = RecordingLlm(ok_reply(), events)
    outcome = expect_ok(await pipeline(llm, think_delay=delay).run(command(short_voice_reply=True)))
    assert outcome.sendable
    assert events == ["generate"]
    assert any("约 12–24 字" in str(message.content) for message in llm.requests[0].messages)
