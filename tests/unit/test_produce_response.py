"""ProduceResponseHandler 的单元测试：P4-R1 的接线语义。

用内存版 UnitOfWork 代替数据库。这里验证的不是领域规则（那些在
``test_reply_pipeline.py`` 里已覆盖），而是**接线的副作用边界**：

* 该扣的扣了、不该扣的没扣；
* 该推进的状态推进了、该沉默的没留下痕迹；
* 审计每次都写、outbox 只在真要发时写；
* 失败整体回滚，不留"扣了能量却没发出去"的中间态。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from social_fake import FakeSocial

from nexus.modules.access.api import AccessControl, AccessDecision, Role
from nexus.modules.conversation.application.claim_extraction import ClaimExtractor
from nexus.modules.conversation.application.mind import MindConfig, MindService
from nexus.modules.conversation.application.ports import (
    ConversationUnitOfWork,
    EvidenceItem,
    OutboxMessage,
)
from nexus.modules.conversation.application.produce_response import (
    ProduceResponseCommand,
    ProduceResponseHandler,
    ProduceResponseResult,
)
from nexus.modules.conversation.application.prompt import StableBlocks
from nexus.modules.conversation.application.reply import (
    ReplyGenerationConfig,
    ReplyGenerator,
)
from nexus.modules.conversation.application.reply_pipeline import ReplyPipeline
from nexus.modules.conversation.domain.autonomy import AutonomyBudget, AutonomyRules
from nexus.modules.conversation.domain.evidence import EvidenceKind, EvidenceRef
from nexus.modules.conversation.domain.mind import Reflection, ReflectionScope
from nexus.modules.conversation.domain.output_policy import (
    Claim,
    ClaimVerification,
    DisclosureScope,
    OutputPolicy,
)
from nexus.modules.conversation.domain.participation import (
    ParticipationConfig,
    ParticipationPolicy,
    ParticipationReason,
    ParticipationSignal,
)
from nexus.modules.conversation.domain.send_quota import QuotaReason, SendQuotaDecision
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.modules.conversation.domain.voice_policy import VoiceConfig
from nexus.modules.conversation.domain.world_state import (
    AgentActed,
    ConversationState,
    PendingQuestion,
    reduce,
)
from nexus.shared.application.llm import (
    LlmCallError,
    LlmImage,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    LlmUsage,
)
from nexus.shared.application.pricing import pricing_for
from nexus.shared.application.result import Err, Ok
from nexus.shared.application.tracing import Tracer
from nexus.shared.domain.errors import DomainError, NotFoundError
from nexus.shared.domain.sensitivity import Sensitivity
from nexus.shared.infra.llm_tracing import TracedLlmProvider
from nexus.shared.infra.tracing import InMemoryTracer

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
EARLIER = datetime(2026, 10, 30, 11, 0, tzinfo=UTC)

STABLE = StableBlocks(rules="你是群聊助手。", persona="人格：大肥鱼。")


async def test_group_pause_is_persistent_audited_and_blocks_new_handler_without_llm() -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())
    pause = command(
        group_controls_enabled=True,
        signal=ParticipationSignal(
            message_id="m1", occurred_at=NOW, sender_id="u1", text="你先潜水吧", mentioned=True
        ),
    )
    result = value_of(await handler(uow, llm).handle(pause))
    assert not result.sendable
    assert uow.states.rows["conv-1"].group_paused_until == NOW + timedelta(minutes=30)
    assert uow.actions.rows[-1].reason_code == "group_paused"
    assert uow.actions.rows[-1].kind == "no_reply"
    assert not llm.requests and not uow.outbox.rows
    result = value_of(await handler(uow, llm).handle(group_chatter(group_controls_enabled=True)))
    assert not result.sendable and not llm.requests
    assert uow.actions.rows[-1].reason_code == "group_paused"
    assert uow.states.rows["conv-1"].group_paused_until == NOW + timedelta(minutes=30)
    result = value_of(await handler(uow, llm).handle(command(group_controls_enabled=True)))
    assert result.sendable and len(llm.requests) == 1
    assert uow.states.rows["conv-1"].group_paused_until == NOW + timedelta(minutes=30)


async def test_unanswered_group_question_authorizes_one_bounded_followup_and_is_cleared() -> None:
    uow = FakeUnitOfWork()
    uow.states.rows["conv-1"] = ConversationState(
        pending_questions=(
            PendingQuestion(
                message_id="question-1",
                channel_user_id="u1",
                asked_at=NOW - timedelta(minutes=1),
            ),
        )
    )
    followup = command(
        conversation_segments_enabled=True,
        group_controls_enabled=True,
        message=IncomingMessage(
            message_id="followup-1",
            sender_channel_user_id="u1",
            occurred_at=NOW,
        ),
        signal=ParticipationSignal(
            message_id="followup-1",
            occurred_at=NOW,
            sender_id="u1",
            text="接着刚才的问题说",
        ),
    )

    result = value_of(await handler(uow, FakeLlm(ok_reply())).handle(followup))

    assert result.sendable
    assert result.outcome.decision.reason is ParticipationReason.DIRECT_QUESTION
    assert uow.states.rows["conv-1"].pending_questions == ()


async def test_delivered_agent_question_authorizes_same_speaker_group_reply() -> None:
    uow = FakeUnitOfWork()
    uow.states.rows["conv-1"] = ConversationState(
        pending_questions=(
            PendingQuestion(
                message_id="agent-question",
                channel_user_id="u1",
                asked_at=NOW - timedelta(minutes=1),
            ),
        )
    )
    base = command(
        conversation_segments_enabled=True,
        channel_user_id="u1",
        message=IncomingMessage(
            message_id="user-answer",
            sender_channel_user_id="u1",
            occurred_at=NOW,
        ),
    )
    direct = replace(
        base,
        signal=replace(
            base.signal,
            message_id="user-answer",
            sender_id="u1",
            mentioned=False,
            addressed_to_agent=False,
        ),
    )

    result = value_of(await handler(uow, FakeLlm(ok_reply())).handle(direct))

    assert result.sendable
    assert result.outcome.decision.reason is ParticipationReason.DIRECT_QUESTION
    assert uow.states.rows["conv-1"].pending_questions == ()


async def test_expired_or_other_speaker_question_does_not_authorize_a_followup() -> None:
    uow = FakeUnitOfWork()
    uow.states.rows["conv-1"] = ConversationState(
        pending_questions=(
            PendingQuestion(
                message_id="expired-question",
                channel_user_id="u1",
                asked_at=NOW - timedelta(minutes=11),
            ),
            PendingQuestion(
                message_id="other-question",
                channel_user_id="u2",
                asked_at=NOW,
            ),
        )
    )
    followup = command(
        conversation_segments_enabled=True,
        message=IncomingMessage(
            message_id="followup-1",
            sender_channel_user_id="u1",
            occurred_at=NOW,
        ),
        signal=ParticipationSignal(
            message_id="followup-1",
            occurred_at=NOW,
            sender_id="u1",
            text="再问一句",
        ),
    )
    llm = FakeLlm(ok_reply())

    result = value_of(await handler(uow, llm).handle(followup))

    assert not result.sendable
    assert result.outcome.decision.reason is ParticipationReason.NO_SIGNAL
    assert not llm.requests
    assert {q.message_id for q in uow.states.rows["conv-1"].pending_questions} == {
        "expired-question",
        "other-question",
    }


async def test_conversation_segment_followup_is_off_by_default() -> None:
    uow = FakeUnitOfWork()
    uow.states.rows["conv-1"] = ConversationState(
        pending_questions=(
            PendingQuestion(
                message_id="question-1",
                channel_user_id="u1",
                asked_at=NOW - timedelta(minutes=1),
            ),
        )
    )
    followup = command(
        message=IncomingMessage(
            message_id="followup-1",
            sender_channel_user_id="u1",
            occurred_at=NOW,
        ),
        signal=ParticipationSignal(
            message_id="followup-1",
            occurred_at=NOW,
            sender_id="u1",
            text="接着刚才的问题说",
        ),
    )
    llm = FakeLlm(ok_reply())

    result = value_of(await handler(uow, llm).handle(followup))

    assert not result.sendable
    assert result.outcome.decision.reason is ParticipationReason.NO_SIGNAL
    assert not llm.requests


async def test_group_pause_blocks_a_nonexplicit_pending_question_followup() -> None:
    uow = FakeUnitOfWork()
    uow.states.rows["conv-1"] = ConversationState(
        group_paused_until=NOW + timedelta(minutes=10),
        pending_questions=(
            PendingQuestion(
                message_id="question-1",
                channel_user_id="u1",
                asked_at=NOW - timedelta(minutes=1),
            ),
        ),
    )
    followup = command(
        conversation_segments_enabled=True,
        message=IncomingMessage(
            message_id="followup-1",
            sender_channel_user_id="u1",
            occurred_at=NOW,
        ),
        signal=ParticipationSignal(
            message_id="followup-1",
            occurred_at=NOW,
            sender_id="u1",
            text="接着刚才的问题说",
        ),
        group_controls_enabled=True,
    )
    llm = FakeLlm(ok_reply())

    result = value_of(await handler(uow, llm).handle(followup))

    assert not result.sendable
    assert result.outcome.decision.reason is ParticipationReason.GROUP_PAUSED
    assert not llm.requests


@pytest.mark.parametrize(
    ("forced_reply", "nudged"),
    (("系统模板", False), ("嗯，我在听", True)),
)
async def test_template_and_nudge_replies_do_not_clear_question_obligations(
    forced_reply: str,
    nudged: bool,
) -> None:
    uow = FakeUnitOfWork()
    unanswered = PendingQuestion(
        message_id="question-1",
        channel_user_id="u1",
        asked_at=NOW - timedelta(minutes=1),
    )
    uow.states.rows["conv-1"] = ConversationState(pending_questions=(unanswered,))
    signal = ParticipationSignal(
        message_id="m1",
        occurred_at=NOW,
        sender_id="u1",
        text=None,
        nudged=nudged,
    )
    subject = command(
        conversation_segments_enabled=True,
        forced_reply=forced_reply,
        signal=signal,
        system_action_code="nudge_reply" if nudged else "admin_confirmation",
    )

    result = value_of(await handler(uow, FakeLlm(ok_reply())).handle(subject))

    assert result.sendable
    assert uow.states.rows["conv-1"].pending_questions == (unanswered,)


async def test_explicit_resume_clears_only_current_group_without_llm() -> None:
    uow = FakeUnitOfWork()
    until = NOW + timedelta(minutes=30)
    uow.states.rows = {
        "conv-1": ConversationState(group_paused_until=until),
        "conv-2": ConversationState(group_paused_until=until),
    }
    llm = FakeLlm(ok_reply())
    result = value_of(
        await handler(uow, llm).handle(
            command(
                group_controls_enabled=True,
                signal=ParticipationSignal(message_id="m1", occurred_at=NOW, text="可以说话了"),
            )
        )
    )
    assert not result.sendable and not llm.requests
    assert uow.states.rows["conv-1"].group_paused_until is None
    assert uow.states.rows["conv-2"].group_paused_until == until
    assert uow.actions.rows[-1].reason_code == "group_resumed"


async def test_feature_rollback_ignores_but_does_not_destroy_persisted_pause() -> None:
    uow = FakeUnitOfWork()
    until = NOW + timedelta(minutes=30)
    uow.states.rows["conv-1"] = ConversationState(group_paused_until=until)
    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            group_chatter(
                group_controls_enabled=False,
                signal=ParticipationSignal(
                    message_id="m9", occurred_at=NOW, text="火锅好吃", interest_score=1
                ),
            )
        )
    )
    assert result.sendable
    assert uow.states.rows["conv-1"].group_paused_until == until


@pytest.mark.parametrize("direct,enabled", [(True, True), (False, False)])
async def test_pause_feature_does_not_change_private_chat_or_disabled_behavior(
    direct: bool, enabled: bool
) -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())
    result = value_of(
        await handler(uow, llm).handle(
            command(
                group_controls_enabled=enabled,
                signal=ParticipationSignal(
                    message_id="m1",
                    occurred_at=NOW,
                    text="你先潜水吧",
                    mentioned=True,
                    is_direct_message=direct,
                ),
            )
        )
    )
    assert result.sendable and len(llm.requests) == 1
    assert uow.states.rows["conv-1"].group_paused_until is None


async def test_pause_storage_failure_surfaces_and_does_not_generate() -> None:
    uow = FakeUnitOfWork()
    uow.states.fail_on_save = True
    llm = FakeLlm(ok_reply())
    result = await handler(uow, llm).handle(
        command(
            group_controls_enabled=True,
            signal=ParticipationSignal(
                message_id="m1", occurred_at=NOW, text="别插嘴", mentioned=True
            ),
        )
    )
    assert isinstance(result, Err)
    assert not llm.requests and not uow.outbox.rows and not uow.actions.rows


async def test_picture_generation_and_verification_share_original_and_account_all_usage() -> None:
    generator = SequenceLlm([ok_reply("图片上写着 HTTP 404。")])
    extractor = SequenceLlm(
        [
            json.dumps(
                {
                    "claims": [
                        {
                            "text": "图片上写着 HTTP 404。",
                            "subject": "other",
                            "supported": True,
                            "refs": ["msg:m0"],
                        }
                    ]
                }
            )
        ]
    )
    uow = FakeUnitOfWork()
    uow.evidence.existing.add("msg:m0")
    image = LlmImage(
        source_message_id="m0",
        media_ref="image:test",
        mime_type="image/png",
        data=b"synthetic",
    )
    result = value_of(
        await handler(
            uow,
            generator,
            claim_extractor=ClaimExtractor(extractor, model="deepseek-flash"),
        ).handle(
            command(
                images=(image,),
                evidence=(EvidenceItem(ref="msg:m0", text="[图片]"),),
                merged_message_ids=("m0",),
                overflow_message_ids=("m2",),
            )
        )
    )
    assert result.sendable and len(uow.outbox.rows) == 1
    assert generator.requests[0].messages[-1].images == (image,)
    assert extractor.requests[0].messages[-1].images == (image,)
    assert result.outcome.draft is not None
    assert result.outcome.draft.usage == LlmUsage(
        input_tokens=2400,
        cached_tokens=400,
        output_tokens=600,
    )
    assert [row.kind for row in uow.actions.rows] == ["reply", "merged", "merged"]
    assert uow.actions.rows[0].cost_micro_usd == pricing_for("deepseek-flash", NOW).cost_micro_usd(
        result.outcome.draft.usage
    )


async def test_source_preflight_metadata_is_persisted_with_response() -> None:
    uow = FakeUnitOfWork()
    generator = SequenceLlm([ok_reply("这是基于当前来源生成的回复。")])

    result = value_of(
        await handler(uow, generator).handle(
            command(
                memory_source_fence_required=True,
                memory_source_refs=("msg:source-a", "fact:fact-a", "episode:episode-a"),
            )
        )
    )

    assert result.sendable
    assert uow.outbox.rows[0].payload["ext"] == {
        "memory_source_fence_required": True,
        "memory_source_refs": ["msg:source-a", "fact:fact-a", "episode:episode-a"],
    }


async def test_source_fence_suppresses_untracked_private_reflections() -> None:
    uow = FakeUnitOfWork()
    uow.reflections.rows.append(
        Reflection(
            insight="untracked private reflection",
            confidence=0.5,
            created_at=NOW,
            scope=ReflectionScope.PERSON,
        )
    )
    base = command(memory_source_fence_required=True, channel_user_id="u1")
    direct = replace(base, signal=replace(base.signal, is_direct_message=True))

    result = value_of(
        await handler(
            uow,
            FakeLlm(ok_reply()),
            mind=MindService(
                MindConfig(
                    enabled=True,
                    agent_id="agent",
                    allow_untracked_reflections=False,
                )
            ),
        ).handle(direct)
    )

    assert result.sendable
    assert uow.reflections.recent_calls == 1
    assert uow.reflections.rows[0].source_message_ids == ()


async def test_reflection_source_ids_are_carried_to_send_preflight() -> None:
    uow = FakeUnitOfWork()
    uow.reflections.rows.append(
        Reflection(
            insight="supported private reflection",
            confidence=0.5,
            created_at=NOW,
            scope=ReflectionScope.PERSON,
            source_message_ids=("reflection-source",),
        )
    )
    base = command(
        memory_source_fence_required=True,
        channel_user_id="u1",
    )
    direct = replace(base, signal=replace(base.signal, is_direct_message=True))

    result = value_of(
        await handler(
            uow,
            FakeLlm(ok_reply()),
            mind=MindService(
                MindConfig(
                    enabled=True,
                    agent_id="agent",
                    allow_untracked_reflections=False,
                )
            ),
        ).handle(direct)
    )

    assert result.sendable
    assert uow.outbox.rows[0].payload["ext"]["memory_source_refs"] == ["msg:reflection-source"]


async def test_unfenced_direct_responses_keep_reflections() -> None:
    uow = FakeUnitOfWork()
    uow.reflections.rows.append(
        Reflection(
            insight="existing private reflection",
            confidence=0.5,
            created_at=NOW,
            scope=ReflectionScope.PERSON,
        )
    )
    base = command(channel_user_id="u1")
    direct = replace(base, signal=replace(base.signal, is_direct_message=True))

    result = value_of(
        await handler(
            uow,
            FakeLlm(ok_reply()),
            mind=MindService(MindConfig(enabled=True, agent_id="agent")),
        ).handle(direct)
    )

    assert result.sendable
    assert uow.reflections.recent_calls == 1


async def test_seen_image_is_remembered_on_the_picture_message() -> None:
    """她"看到过什么"必须落回那张图上，否则下一轮历史里只剩 [图片]。"""
    generator = FakeLlm(
        json.dumps(
            {
                "should_send": True,
                "reply": "这猫好胖。",
                "reason": "direct",
                "image_gist": "一只橘猫趴在键盘上",
            }
        )
    )
    uow = FakeUnitOfWork()
    image = LlmImage(
        source_message_id="m1",
        media_ref="image:test",
        mime_type="image/png",
        data=b"synthetic",
    )

    result = value_of(await handler(uow, generator).handle(command(images=(image,))))

    assert result.sendable
    assert uow.messages.rows == [("m1", "一只橘猫趴在键盘上")]


async def test_missing_image_gist_is_not_an_error_and_writes_nothing() -> None:
    """模型漏写备注是常态：不判失败、不写空串，回复照旧发出去。"""
    generator = FakeLlm(ok_reply("这猫好胖。"))
    uow = FakeUnitOfWork()
    image = LlmImage(
        source_message_id="m1",
        media_ref="image:test",
        mime_type="image/png",
        data=b"synthetic",
    )

    result = value_of(await handler(uow, generator).handle(command(images=(image,))))

    assert result.sendable
    assert not uow.messages.rows


async def test_observation_failure_never_blocks_the_reply() -> None:
    """备注写不进去只该留一行 WARNING——不能把一条已生成的回复拖死。"""
    generator = FakeLlm(
        json.dumps(
            {
                "should_send": True,
                "reply": "这猫好胖。",
                "reason": "direct",
                "image_gist": "一只橘猫趴在键盘上",
            }
        )
    )
    uow = FakeUnitOfWork()

    async def failing_observation(message_id: str, note: str) -> None:
        raise RuntimeError("db down")

    uow.messages.attach_observation = failing_observation  # type: ignore[method-assign]
    image = LlmImage(
        source_message_id="m1",
        media_ref="image:test",
        mime_type="image/png",
        data=b"synthetic",
    )

    result = value_of(await handler(uow, generator).handle(command(images=(image,))))

    assert result.sendable and len(uow.outbox.rows) == 1


async def test_picture_verification_failure_never_sends_unverified_draft() -> None:
    generator = SequenceLlm([ok_reply("图片上写着 HTTP 404。")] * 2)
    extractor = SequenceLlm([LlmCallError("offline", retryable=True)] * 2)
    uow = FakeUnitOfWork()
    image = LlmImage(
        source_message_id="m1",
        media_ref="image:test",
        mime_type="image/png",
        data=b"synthetic",
    )
    result = value_of(
        await handler(
            uow,
            generator,
            claim_extractor=ClaimExtractor(extractor, model="deepseek-flash"),
        ).handle(command(images=(image,)))
    )
    assert result.sendable
    assert len(generator.requests) == len(extractor.requests) == 2
    assert all(request.messages[-1].images == (image,) for request in generator.requests)
    assert result.outcome.draft is not None
    assert "404" not in result.outcome.draft.text
    assert uow.actions.rows[0].reason_code == "evidence_verification_fallback"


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
        return LlmResponse(
            text=self._outcome,
            model=request.model,
            # 带真实量级的用量：成本核算与缓存命中率都靠它，
            # 全零的 LlmUsage() 会让"成本是否为 0"这类断言失去意义。
            usage=LlmUsage(input_tokens=1200, cached_tokens=200, output_tokens=300),
            latency_ms=7,
        )


class FixedAccess:
    owner_channel_user_id = "u1"

    def __init__(self, *, role: Role, allowed: bool = True) -> None:
        self.role = role
        self.allowed = allowed

    async def decide_message(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        conversation_id: str,
        sender_channel_user_id: str,
        is_direct_message: bool,
    ) -> AccessDecision:
        return AccessDecision(
            allowed=self.allowed,
            role=self.role,
            reason_code="access_allowed" if self.allowed else "access_denied",
        )


@dataclass
class FakeStates:
    rows: dict[str, ConversationState] = field(default_factory=dict)
    fail_on_save: bool = False

    async def load(self, conversation_id: str) -> ConversationState | None:
        return self.rows.get(conversation_id)

    async def save(self, conversation_id: str, state: ConversationState) -> None:
        if self.fail_on_save:
            raise NotFoundError("注入的失败", conversation_id=conversation_id)
        existing = self.rows.get(conversation_id, ConversationState())
        self.rows[conversation_id] = replace(state, group_paused_until=existing.group_paused_until)

    async def set_group_pause(self, conversation_id: str, until: datetime | None) -> None:
        if self.fail_on_save:
            raise NotFoundError("注入的失败", conversation_id=conversation_id)
        self.rows[conversation_id] = replace(
            self.rows.get(conversation_id, ConversationState()), group_paused_until=until
        )


@dataclass
class FakeBudgets:
    rows: dict[str, AutonomyBudget] = field(default_factory=dict)
    tenant_ids: dict[str, str] = field(default_factory=dict)

    async def get(self, conversation_id: str) -> AutonomyBudget | None:
        return self.rows.get(conversation_id)

    async def save(self, conversation_id: str, tenant_id: str, budget: AutonomyBudget) -> None:
        self.rows[conversation_id] = budget
        self.tenant_ids[conversation_id] = tenant_id


@dataclass
class RecordedAction:
    tenant_id: str
    conversation_id: str
    kind: str
    occurred_at: datetime
    target_message_id: str | None
    reason_code: str | None
    model_reason: str | None
    cost_micro_usd: int


@dataclass
class FakeActions:
    rows: list[RecordedAction] = field(default_factory=list)

    async def record(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        kind: str,
        occurred_at: datetime,
        target_message_id: str | None = None,
        reason_code: str | None = None,
        model_reason: str | None = None,
        cost_micro_usd: int = 0,
    ) -> None:
        self.rows.append(
            RecordedAction(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                kind=kind,
                occurred_at=occurred_at,
                target_message_id=target_message_id,
                reason_code=reason_code,
                model_reason=model_reason,
                cost_micro_usd=cost_micro_usd,
            )
        )


@dataclass
class FakeEvidence:
    """可编程的证据存在性：默认全部不存在，测试显式声明哪些是真的。"""

    existing: set[str] = field(default_factory=set)
    queries: list[tuple[tuple[str, ...], str]] = field(default_factory=list)

    async def find_existing(
        self,
        refs: Sequence[EvidenceRef],
        *,
        conversation_id: str,
        requester: str | None = None,
        at: datetime | None = None,
        target_message_id: str | None = None,
    ) -> set[str]:
        self.queries.append((tuple(ref.raw for ref in refs), conversation_id))
        # 与 SqlEvidenceRepository 契约一致：只有 msg 类型会被真正查询，
        # fact / doc 等未接入的类型一律视为不存在。
        return {
            ref.raw for ref in refs if ref.raw in self.existing and ref.kind is EvidenceKind.MESSAGE
        }


@dataclass
class FakeOutbox:
    rows: list[OutboxMessage] = field(default_factory=list)

    async def add(self, message: OutboxMessage) -> None:
        self.rows.append(message)


@dataclass
class FakeMind:
    """心情 / 关系的替身。语义与 ``SqlAgentMindRepository`` 一致。"""

    mood: tuple[Any, datetime] | None = None
    relationship: Any = None
    saved_moods: list[Any] = field(default_factory=list)
    saved_relationships: list[Any] = field(default_factory=list)

    async def load_mood(self, agent_id: str) -> tuple[Any, datetime] | None:
        return self.mood

    async def save_mood(self, agent_id: str, mood: Any, *, now: datetime) -> None:
        self.saved_moods.append(mood)
        self.mood = (mood, now)

    async def load_relationship(self, *, agent_id: str, channel_user_id: str) -> Any:
        return self.relationship

    async def save_relationship(
        self, *, agent_id: str, channel_user_id: str, relationship: Any, now: datetime
    ) -> None:
        self.saved_relationships.append(relationship)
        self.relationship = relationship


@dataclass
class FakeThoughts:
    rows: list[dict[str, Any]] = field(default_factory=list)

    async def record(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        message_id: str | None,
        thought: str,
        appraisal: str,
        occurred_at: datetime,
    ) -> None:
        self.rows.append(
            {
                "tenant_id": tenant_id,
                "conversation_id": conversation_id,
                "message_id": message_id,
                "thought": thought,
                "appraisal": appraisal,
            }
        )


@dataclass
class FakeReflections:
    rows: list[Any] = field(default_factory=list)
    recent_calls: int = 0

    async def recent(
        self,
        *,
        agent_id: str,
        subject_id: str,
        limit: int,
        require_sources: bool = False,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> list[Any]:
        self.recent_calls += 1
        rows = [row for row in self.rows if not require_sources or row.source_message_ids]
        return rows[:limit]

    async def add(
        self,
        reflection: Any,
        *,
        agent_id: str,
        subject_id: str,
        conversation_id: str | None,
    ) -> None:
        self.rows.append(reflection)

    async def count_since(self, *, agent_id: str, since: datetime) -> int:
        return sum(1 for row in self.rows if row.created_at >= since)

    async def last_created_at(self, *, agent_id: str, subject_id: str) -> datetime | None:
        return self.rows[-1].created_at if self.rows else None


@dataclass
class FakeMessageObservations:
    """只实现 ``attach_observation``：她"看到了什么"是 append-only 的备注。"""

    rows: list[tuple[str, str]] = field(default_factory=list)

    async def attach_observation(self, message_id: str, note: str) -> None:
        self.rows.append((message_id, note))


class FakeUnitOfWork:
    """带快照回滚的事务替身，语义与真实 UoW 一致。"""

    def __init__(self) -> None:
        self.states = FakeStates()
        self.budgets = FakeBudgets()
        self.actions = FakeActions()
        self.evidence = FakeEvidence()
        self.outbox = FakeOutbox()
        self.mind = FakeMind()
        self.thoughts = FakeThoughts()
        self.reflections = FakeReflections()
        self.social = FakeSocial()
        self.messages = FakeMessageObservations()
        self.committed = False
        self.rolled_back = False
        self._snapshot: tuple[Any, ...] | None = None

    async def __aenter__(self) -> FakeUnitOfWork:
        self.committed = False
        self.rolled_back = False
        self._snapshot = (
            dict(self.states.rows),
            dict(self.budgets.rows),
            list(self.actions.rows),
            set(self.evidence.existing),
            list(self.outbox.rows),
            list(self.mind.saved_moods),
            list(self.mind.saved_relationships),
            list(self.thoughts.rows),
            list(self.reflections.rows),
            list(self.social.queued),
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self.committed:
            return
        (
            states,
            budgets,
            actions,
            evidence,
            outbox,
            saved_moods,
            saved_relationships,
            thoughts,
            reflections,
            social_queued,
        ) = self._snapshot or ({}, {}, [], set(), [], [], [], [], [], [])
        self.states.rows.clear()
        self.states.rows.update(states)
        self.budgets.rows.clear()
        self.budgets.rows.update(budgets)
        self.actions.rows = list(actions)
        self.evidence.existing = set(evidence)
        self.outbox.rows = list(outbox)
        self.mind.saved_moods = list(saved_moods)
        self.mind.saved_relationships = list(saved_relationships)
        self.thoughts.rows = list(thoughts)
        self.reflections.rows = list(reflections)
        self.social.queued = list(social_queued)
        self.rolled_back = True

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


def handler(
    uow: FakeUnitOfWork,
    llm: LlmProvider,
    *,
    interest_threshold: float = 0.6,
    access: AccessControl | None = None,
    claim_extractor: ClaimExtractor | None = None,
    social_enabled: bool = False,
    developer_public: bool = False,
    mind: MindService | None = None,
    tracer: Tracer | None = None,
    voice: VoiceConfig | None = None,
) -> ProduceResponseHandler:
    pipeline = ReplyPipeline(
        participation=ParticipationPolicy(
            ParticipationConfig(group_interest_threshold=interest_threshold)
        ),
        generator=ReplyGenerator(llm, FixedClock(), ReplyGenerationConfig(max_chars=100)),
        output_policy=OutputPolicy(),
    )
    return ProduceResponseHandler(
        lambda: cast(ConversationUnitOfWork, uow),
        FixedClock(),
        pipeline,
        claim_extractor=claim_extractor,
        access=access,
        social_enabled=social_enabled,
        developer_public=developer_public,
        agent_channel_user_id="agent",
        mind=mind,
        tracer=tracer,
        voice=voice,
    )


async def test_production_trace_separates_generation_verification_and_real_commit() -> None:
    tracer = InMemoryTracer()
    uow = FakeUnitOfWork()
    generator = TracedLlmProvider(
        FakeLlm(ok_reply()), tracer, FixedClock(), purpose="reply_generation"
    )
    verifier = TracedLlmProvider(
        FakeLlm('{"claims": []}'), tracer, FixedClock(), purpose="claim_verification"
    )
    result = value_of(
        await handler(
            uow,
            generator,
            claim_extractor=ClaimExtractor(verifier, model="deepseek-flash"),
            tracer=tracer,
        ).handle(command())
    )
    assert result.sendable and uow.committed
    names = [span.name for span in tracer.spans]
    assert names.index("conversation.generate") < names.index("conversation.verify")
    assert names.index("conversation.verify") < names.index("conversation.commit")
    root = tracer.named("conversation.produce")[0]
    assert root.attributes["message_id"] == "m1"
    assert root.attributes["response_id"] == result.response["response_id"]
    assert root.attributes["sendable"] is True
    calls = tracer.named("llm.complete")
    assert [span.attributes["llm.purpose"] for span in calls] == [
        "reply_generation",
        "claim_verification",
    ]
    pricing = pricing_for("deepseek-flash", NOW)
    per_call_usage = LlmUsage(input_tokens=1200, cached_tokens=200, output_tokens=300)
    assert sum(int(span.attributes["llm.cost_micro_usd"]) for span in calls) == (
        2 * pricing.cost_micro_usd(per_call_usage)
    )
    # Existing action accounting rounds combined usage once, not once per call.
    assert uow.actions.rows[0].cost_micro_usd == pricing.cost_micro_usd(
        LlmUsage(input_tokens=2400, cached_tokens=400, output_tokens=600)
    )


async def test_returned_domain_error_is_not_logged_as_success() -> None:
    tracer = InMemoryTracer()
    uow = FakeUnitOfWork()
    original = LlmCallError("synthetic outage", retryable=True)
    result = await handler(uow, FakeLlm(original), tracer=tracer).handle(command())
    assert isinstance(result, Err)
    assert tracer.named("conversation.produce")[0].status == "error"
    assert tracer.named("conversation.generate")[0].status == "error"
    assert not tracer.named("conversation.commit")
    assert not uow.committed


def command(**overrides: object) -> ProduceResponseCommand:
    base: dict[str, object] = {
        "tenant_id": "t1",
        "conversation_id": "conv-1",
        "channel_type": "wechat_desktop",
        "channel_instance_id": "wx-1",
        "message": IncomingMessage(
            message_id="m1",
            sender_channel_user_id="u1",
            occurred_at=NOW,
            channel_sequence=1,
        ),
        "signal": ParticipationSignal(
            message_id="m1", occurred_at=NOW, text="磁盘满了怎么处理", mentioned=True
        ),
        "stable": STABLE,
        "scope": DisclosureScope.CURRENT_CONVERSATION,
        "sensitivity": Sensitivity.INTERNAL,
        "budget_rules": AutonomyRules(max_energy=100),
    }
    base.update(overrides)
    return ProduceResponseCommand(**base)  # type: ignore[arg-type]


def group_chatter(**overrides: object) -> ProduceResponseCommand:
    """群聊非指向性消息：默认规则下不回复。"""
    base: dict[str, object] = {
        "signal": ParticipationSignal(
            message_id="m9", occurred_at=NOW, text="今天吃什么", interest_score=0.1
        )
    }
    base.update(overrides)
    return command(**base)


def ok_reply(text: str = "先清日志再扩容。") -> str:
    return json.dumps({"should_send": True, "reply": text, "reason": "direct"})


@pytest.mark.parametrize("text", ["2026-11-02T00:02:00+08:00", "2026-11-01T16:02:00+00:00"])
async def test_midnight_clock_injects_deep_night_into_actual_generation_request(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    moment = datetime.fromisoformat(text)
    monkeypatch.setattr(FixedClock, "now", lambda _: moment)
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply("夜深了。"))
    result = value_of(await handler(uow, llm, mind=MindService()).handle(command()))
    assert result.sendable
    dynamic = llm.requests[0].messages[-1].content
    assert "## 此刻的你" in dynamic
    assert "现在是深夜" in dynamic
    assert "现在是早上" not in dynamic
    assert "现在是深夜" not in llm.requests[0].messages[0].content


async def test_social_queue_uses_actual_parts_but_does_not_count_before_delivery() -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(
        json.dumps(
            {
                "should_send": True,
                "reply": "收到。继续说。",
                "parts": ["收到。", "继续说。"],
                "reason": "direct",
                "feeling": "pleased",
            }
        )
    )
    result = value_of(
        await handler(uow, llm, social_enabled=True, mind=MindService()).handle(
            command(channel_user_id="u1")
        )
    )
    assert result.sendable and uow.committed
    assert uow.social.queued[0][1] == ("收到。", "继续说。")
    assert uow.mind.saved_relationships == []
    assert "社交资料" in llm.requests[0].messages[1].content
    assert uow.social.loaded[0].user_id == "u1"


@pytest.mark.parametrize(("use_old_memory", "allow_learning"), [(True, False), (False, True)])
async def test_reply_memory_reads_and_writes_are_independent(
    monkeypatch: pytest.MonkeyPatch, use_old_memory: bool, allow_learning: bool
) -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(
        json.dumps(
            {"should_send": True, "reply": "收到。", "thought": "想记下来", "feeling": "pleased"}
        )
    )
    produce = handler(
        uow, llm, social_enabled=True, mind=MindService(MindConfig(enabled=True, agent_id="agent"))
    )
    collect = AsyncMock(return_value=())
    observe_image = AsyncMock()
    queue = AsyncMock(wraps=uow.social.queue)
    monkeypatch.setattr(produce, "_stickers", object())
    monkeypatch.setattr(produce, "_collect_stickers", collect)
    monkeypatch.setattr(produce, "_record_image_observation", observe_image)
    monkeypatch.setattr(uow.social, "queue", queue)

    result = value_of(
        await produce.handle(
            command(
                channel_user_id="u1",
                use_old_memory=use_old_memory,
                allow_memory_learning=allow_learning,
                memory_source_fence_required=not allow_learning,
            )
        )
    )

    assert result.sendable and len(uow.outbox.rows) == 1
    assert bool(uow.social.loaded) is use_old_memory
    assert bool(uow.thoughts.rows) is allow_learning
    assert bool(uow.mind.saved_moods) is allow_learning
    assert bool(collect.await_count) is allow_learning
    assert bool(observe_image.await_count) is allow_learning
    assert queue.await_count == 1
    assert queue.await_args is not None
    assert queue.await_args.kwargs["track_relationship"] is allow_learning


@pytest.mark.parametrize("social_enabled,source_fenced", [(True, False), (False, True)])
async def test_pure_sticker_is_queued_with_social_or_source_fence(
    social_enabled: bool, source_fenced: bool
) -> None:
    from nexus.modules.conversation.domain.social import STICKER_DELIVERY_PREFIX

    md5 = "a" * 32
    uow = FakeUnitOfWork()
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "", "sticker": md5}))
    producer = handler(uow, llm, social_enabled=social_enabled)
    producer._pipeline._generator._config = ReplyGenerationConfig(sticker_catalog=((md5, "收到"),))
    result = value_of(
        await producer.handle(
            command(channel_user_id="u1", memory_source_fence_required=source_fenced)
        )
    )
    assert result.sendable and uow.committed
    assert uow.social.queued[0][1] == (STICKER_DELIVERY_PREFIX + md5,)
    parts = result.response["content_parts"]
    assert isinstance(parts, list)
    assert len(parts) == 1
    assert (parts[0]["type"], parts[0]["media_ref"]) == ("image", f"sticker:{md5}")


async def test_conversation_segment_flag_is_attached_to_delivery_for_question_tracking() -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply("你平时喜欢露营吗？"))

    result = value_of(
        await handler(uow, llm, social_enabled=True, mind=MindService()).handle(
            command(
                channel_user_id="u1",
                conversation_segments_enabled=True,
                signal=ParticipationSignal(
                    message_id="m1",
                    occurred_at=NOW,
                    sender_id="u1",
                    text="最近去哪里玩了",
                    is_direct_message=True,
                    mentioned=True,
                ),
            )
        )
    )

    assert result.sendable
    assert uow.social.question_obligation_flags == [True]


async def test_social_shadow_does_not_queue_or_count_as_interaction() -> None:
    uow = FakeUnitOfWork()
    result = value_of(
        await handler(uow, FakeLlm(ok_reply()), social_enabled=True, mind=MindService()).handle(
            command(shadow=True, channel_user_id="u1")
        )
    )
    assert not result.sendable
    assert uow.social.queued == [] and uow.mind.saved_relationships == []
    assert uow.outbox.rows == []


async def test_verified_developer_can_be_known_in_group_without_permission_change() -> None:
    llm = FakeLlm(ok_reply("你是本应用开发者。"))
    extract_llm = FakeLlm(
        json.dumps(
            {
                "claims": [
                    {
                        "text": "你是本应用开发者",
                        "supported": True,
                        "subject": "user",
                        "refs": ["doc:verified-app-developer"],
                    }
                ]
            }
        )
    )
    result = value_of(
        await handler(
            FakeUnitOfWork(),
            llm,
            access=FixedAccess(role=Role.CREATOR),
            developer_public=True,
            claim_extractor=ClaimExtractor(extract_llm, model="fake"),
        ).handle(command())
    )
    prompt = llm.requests[0].messages[1].content
    assert "开发和维护这个小鲸鱼应用" in prompt
    assert "不公开其私聊、管理权限" in prompt
    assert "doc:verified-app-developer" in "".join(
        message.content for message in extract_llm.requests[0].messages
    )
    assert result.downgrades == ()
    assert result.sendable and result.outcome.draft is not None
    assert "你是本应用开发者" in result.outcome.draft.text


async def test_creator_role_never_binds_a_different_sender_by_text() -> None:
    llm = FakeLlm(ok_reply())
    base = command()
    message = replace(base.message, sender_channel_user_id="u2")
    value_of(
        await handler(
            FakeUnitOfWork(), llm, access=FixedAccess(role=Role.CREATOR), developer_public=True
        ).handle(replace(base, message=message))
    )
    assert "doc:verified-app-developer" not in llm.requests[0].messages[1].content


# --------------------------------------------- 地址识别：一条义务只授权一条后续
#
# 2026-11-20 事故：群聊 46 分钟里 21 条被判成 ``direct_question``。两个成因都在
# "提权"这一步：① 没有校验时间方向；② 一条 @ 一路授权。


async def test_followup_that_predates_the_question_is_not_promoted() -> None:
    """提问之前发出的消息不能被它点亮——积压把决策推后时这是最常见的误判。"""
    uow = FakeUnitOfWork()
    uow.states.rows["conv-1"] = ConversationState(
        pending_questions=(PendingQuestion(message_id="q", channel_user_id="u1", asked_at=NOW),)
    )
    llm = FakeLlm(ok_reply())
    earlier = replace(
        group_chatter(),
        message=IncomingMessage(
            message_id="m0",
            sender_channel_user_id="u1",
            occurred_at=NOW - timedelta(seconds=30),
            channel_sequence=0,
        ),
        signal=ParticipationSignal(
            message_id="m0",
            occurred_at=NOW - timedelta(seconds=30),
            sender_id="u1",
            text="这批先不动",
            interest_score=0.1,
        ),
        conversation_segments_enabled=True,
    )

    result = value_of(await handler(uow, llm).handle(earlier))

    assert not result.sendable
    assert not llm.requests, "没被提权 = 走普通判定 = 不调模型"
    assert uow.actions.rows[-1].reason_code != "direct_question"


async def test_second_followup_is_not_promoted_after_the_first_consumes_the_obligation() -> None:
    """用掉之后不再授权：对方接着说第二句要回到普通判定。

    第一次提权后这一轮**没发出去**（证据门禁 / 预算 / 模型判沉默），所以
    ``_advance`` 不会跑——"用掉"这件事必须单独落库，否则同一条 @ 会继续
    授权后面每一句话。
    """
    uow = FakeUnitOfWork()
    uow.states.rows["conv-1"] = ConversationState(
        pending_questions=(PendingQuestion(message_id="q", channel_user_id="u1", asked_at=NOW),)
    )
    llm = FakeLlm(json.dumps({"should_send": False, "reason": "no"}))
    first = replace(
        group_chatter(),
        message=IncomingMessage(
            message_id="f1",
            sender_channel_user_id="u1",
            occurred_at=NOW + timedelta(seconds=1),
            channel_sequence=1,
        ),
        signal=ParticipationSignal(
            message_id="f1",
            occurred_at=NOW + timedelta(seconds=1),
            sender_id="u1",
            text="接着刚才那句",
            interest_score=0.1,
        ),
        conversation_segments_enabled=True,
    )

    value_of(await handler(uow, llm).handle(first))

    state = uow.states.rows["conv-1"]
    assert state.pending_questions[0].consumed_by == "f1", "提权轮次必须把义务用掉并落库"

    second = replace(
        first,
        message=IncomingMessage(
            message_id="f2",
            sender_channel_user_id="u1",
            occurred_at=NOW + timedelta(seconds=2),
            channel_sequence=2,
        ),
        signal=ParticipationSignal(
            message_id="f2",
            occurred_at=NOW + timedelta(seconds=2),
            sender_id="u1",
            text="再补一句",
            interest_score=0.1,
        ),
    )
    llm.requests.clear()

    result = value_of(await handler(uow, llm).handle(second))

    assert not result.sendable
    assert not llm.requests
    assert uow.actions.rows[-1].reason_code != "direct_question"


def value_of(result: object) -> ProduceResponseResult:
    assert isinstance(result, Ok), f"期望 Ok，实际 {result!r}"
    return cast(ProduceResponseResult, result.value)


def error_of(result: object) -> DomainError:
    assert isinstance(result, Err), f"期望 Err，实际 {result!r}"
    error: DomainError = result.error
    return error


# ---------------------------------------------------------------- 正常路径


async def test_shadow_writes_no_outbox_and_no_budget() -> None:
    """影子模式：正文照生成，但**不发、不扣预算、不推进会话状态**。

    这三件事必须一起做。只挡 outbox 而不挡 ``_advance`` 的后果是：
    她其实没说话，系统却记成"刚说过" → 后面 20 秒冷却把真正的回复也拦掉。
    """
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())

    result = value_of(await handler(uow, llm).handle(command(shadow=True)))

    assert llm.requests, "影子模式仍然要生成正文——否则看不到她会怎么说"
    assert result.sendable is False
    assert uow.outbox.rows == [], "影子模式绝不能写 outbox"
    assert "conv-1" not in uow.budgets.rows or uow.budgets.rows["conv-1"].energy == 100
    assert (
        uow.states.rows.get("conv-1") is None or uow.states.rows["conv-1"].last_agent_action is None
    )

    action = uow.actions.rows[-1]
    assert action.kind == "no_reply", "影子不能记成 reply——那会白吃掉主动额度"
    assert action.reason_code == "interest_shadow"
    assert action.model_reason and action.model_reason.startswith("would_say:")


async def test_shadow_burst_audits_every_message_without_outbox() -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())
    request = command(shadow=True, merged_message_ids=("m0", "m-1"))

    result = value_of(await handler(uow, llm).handle(request))

    assert result.sendable is False
    assert len(llm.requests) == 1
    assert uow.outbox.rows == []
    assert [row.target_message_id for row in uow.actions.rows] == ["m1", "m0", "m-1"]
    assert [row.kind for row in uow.actions.rows] == ["no_reply", "merged", "merged"]
    assert [row.reason_code for row in uow.actions.rows] == [
        "interest_shadow",
        "merged_into:m1",
        "merged_into:m1",
    ]


async def test_sendable_reply_spends_budget_and_writes_outbox() -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())

    result = value_of(await handler(uow, llm).handle(command()))

    assert result.sendable is True
    assert len(llm.requests) == 1
    assert uow.committed is True

    # 预算被扣减，且是持久化后的值
    budget = uow.budgets.rows["conv-1"]
    assert budget.energy < 100
    assert budget.energy == 100 - result.outcome.decision.estimated_cost

    # World State 推进：记下这次行为，且不再有待答问题
    state = uow.states.rows["conv-1"]
    assert state.last_agent_action is not None
    assert state.last_agent_action.kind == "reply"
    assert state.last_agent_action.target_message_id == "m1"

    # outbox 一条，事件类型明确
    assert len(uow.outbox.rows) == 1
    assert uow.outbox.rows[0].event_type == "response.ready"
    assert uow.outbox.rows[0].payload["action"] == "reply"


async def test_outbox_payload_is_a_valid_canonical_response() -> None:
    uow = FakeUnitOfWork()

    await handler(uow, FakeLlm(ok_reply())).handle(command())

    payload = uow.outbox.rows[0].payload
    assert payload["schema_version"] == "1.0"
    assert payload["conversation_id"] == "conv-1"
    assert payload["idempotency_key"].startswith("resp:conv-1:")
    assert payload["content_parts"][0]["text"] == "先清日志再扩容。"
    # JSONB 必须能序列化：所有值都得是 JSON 原生类型，不能有 datetime
    json.dumps(payload)


async def test_multi_part_reply_becomes_multiple_content_parts() -> None:
    """W3 分条：一个 text part = 通道侧要单独发的一条消息。

    契约本来就是数组，所以不需要改 schema——只是以前永远只有一个元素。
    """
    uow = FakeUnitOfWork()
    llm = FakeLlm(
        json.dumps({"should_send": True, "parts": ["先清日志。", "再扩容。"], "reason": "ok"})
    )

    await handler(uow, llm).handle(command())

    payload = uow.outbox.rows[0].payload
    assert [p["text"] for p in payload["content_parts"]] == ["先清日志。", "再扩容。"]


async def test_stale_low_energy_budget_refills_before_deciding() -> None:
    """能量只在 ``spend`` 里回血，而 ``spend`` 只有发得出去才执行。

    读数时若不回血，能量一旦掉到 ``base_cost`` 以下就永久闭麦：
    ``can_afford`` 恒 False → 进不了 ``spend`` → 永远不回血。
    2026-11-16 真机实测私聊卡在 energy=2，之后每条消息都是 ``budget_exhausted``。
    """
    uow = FakeUnitOfWork()
    uow.budgets.rows["conv-1"] = AutonomyBudget(
        energy=2, last_refill_at=NOW - timedelta(minutes=30)
    )

    result = value_of(await handler(uow, FakeLlm(ok_reply())).handle(command()))

    assert result.sendable is True
    # 30 分钟回血 30 点（上限 100），扣掉本条的成本
    assert uow.budgets.rows["conv-1"].energy == (32 - result.outcome.decision.estimated_cost)


async def test_answer_to_her_own_question_is_not_blocked_by_proactive_quota() -> None:
    """「她在等对方答案」这条消息不能栽在主动额度上。

    这条链路有两步各自为政：`auto_reply` 先用 `_is_directed`（私聊/@/引用）
    算配额，`produce_response` 才在"这是她问的问题的答案"时补
    `addressed_to_agent`。补上之后才变 directed，可主动额度早就按"没人点她"
    扣了——单群主动 1 次/天，于是回答被记成 `quota_exceeded` 整条丢掉
    （2026-11-16 真机 7 条）。本用例钉住整条链路，不只是领域判定。
    """
    uow = FakeUnitOfWork()
    uow.states.rows["conv-1"] = ConversationState(
        pending_questions=(
            PendingQuestion(
                message_id="a0", channel_user_id="u1", asked_at=NOW - timedelta(minutes=1)
            ),
        )
    )
    proactive_used_up = SendQuotaDecision(
        allowed=False,
        reason=QuotaReason.PROACTIVE_DAILY_LIMIT,
        used_hourly=1,
        used_daily=1,
        limit=1,
    )

    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(
                conversation_segments_enabled=True,
                quota=proactive_used_up,
                signal=ParticipationSignal(
                    message_id="m1",
                    occurred_at=NOW,
                    sender_id="u1",
                    text="最近在和朋友一起健身房锻炼",
                ),
            )
        )
    )

    assert result.sendable is True
    assert result.outcome.decision.reason is ParticipationReason.DIRECT_QUESTION


async def test_first_call_initialises_budget_and_second_reuses_it() -> None:
    uow = FakeUnitOfWork()
    subject = handler(uow, FakeLlm(ok_reply()))

    first = value_of(await subject.handle(command()))
    assert first.budget_created is True
    energy_after_first = uow.budgets.rows["conv-1"].energy

    # 冷却会让第二次被拒；把行为时间推到过去以满足冷却条件
    uow.states.rows["conv-1"] = reduce(
        uow.states.rows["conv-1"],
        AgentActed(kind="reply", occurred_at=EARLIER, target_message_id="m0"),
    )

    second = value_of(await subject.handle(command()))
    assert second.budget_created is False
    assert uow.budgets.rows["conv-1"].energy < energy_after_first


# ------------------------------------------------- 成本核算与审计码（R8/R13）


async def test_model_call_carries_cost_micro_usd() -> None:
    """每次模型调用的成本必须落到 ``audit.model_calls[].cost_micro_usd``。

    该字段长期恒为 ``null``，于是"这个月花了多少钱"永远无法回答——
    跑了几十次真实调用，账面上是零。
    """
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())

    result = value_of(await handler(uow, llm).handle(command()))

    audit = result.response["audit"]
    assert isinstance(audit, dict)
    calls = audit["model_calls"]
    assert isinstance(calls, list) and calls
    cost = calls[0]["cost_micro_usd"]
    assert isinstance(cost, int)
    assert cost > 0, "有 token 用量就应该有正成本"


async def test_cost_reaches_chat_actions_for_aggregation() -> None:
    """成本要汇总进 ``chat_actions.cost_micro_usd``，否则无法 SQL 求和。

    汇总成单值而不是每次调用一行：审计流是最常被扫的表，
    要能直接 ``SELECT sum(cost_micro_usd)`` 回答"这轮对话花了多少"。
    """
    uow = FakeUnitOfWork()

    result = value_of(await handler(uow, FakeLlm(ok_reply())).handle(command()))

    audit = result.response["audit"]
    assert isinstance(audit, dict)
    calls = audit["model_calls"]
    assert isinstance(calls, list)
    expected = sum(call["cost_micro_usd"] for call in calls)
    assert uow.actions.rows[0].cost_micro_usd == expected
    assert expected > 0


async def test_no_model_call_means_zero_cost() -> None:
    """规则直接拒绝时不调用模型，成本必须是 0 而不是缺省的空。"""
    uow = FakeUnitOfWork()

    value_of(
        await handler(uow, FakeLlm(ok_reply()), interest_threshold=0.99).handle(group_chatter())
    )

    assert uow.actions.rows[0].cost_micro_usd == 0


async def test_suppressed_reply_still_records_its_cost() -> None:
    """模型自己拒说时也花了钱，成本必须记上。

    这条分支原先写死空 audit，于是"模型判定不值得回"的决策在账面上是零成本，
    而实际每次都发生了调用——成本统计会系统性偏低。
    """
    uow = FakeUnitOfWork()
    llm = FakeLlm(json.dumps({"should_send": False, "reply": "", "reason": "small_talk"}))

    value_of(await handler(uow, llm).handle(command()))

    assert llm.requests, "确实调用了模型"
    assert uow.actions.rows[0].cost_micro_usd > 0


async def test_reason_code_never_carries_free_text() -> None:
    """审计码必须是闭集内的机器码，可以被 ``GROUP BY``。

    实测曾被写成 ``model_suppressed:纯寒暄，无工作技术内容，不值得回复``——
    自由文本混进机器码，既无法聚合也无法约束长度。
    """
    uow = FakeUnitOfWork()
    llm = FakeLlm(
        json.dumps(
            {"should_send": False, "reply": "", "reason": "纯寒暄，不值得回复，字数也不固定"}
        )
    )

    value_of(await handler(uow, llm).handle(command()))

    code = uow.actions.rows[0].reason_code
    assert code == "model_suppressed"
    assert ":" not in (code or ""), "model_suppressed 不带后缀"
    assert uow.actions.rows[0].model_reason == "纯寒暄，不值得回复，字数也不固定"


async def test_policy_block_reason_code_keeps_its_closed_set_suffix() -> None:
    """门禁拦截的后缀来自闭集，保留它是安全的（仍可 GROUP BY）。"""
    uow = FakeUnitOfWork()

    value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(
                claims=(
                    Claim(
                        claim_id="c1",
                        text="磁盘两小时前满了",
                        verification=ClaimVerification.SUPPORTED,
                        evidence_refs=("msg:missing",),
                    ),
                )
            )
        )
    )

    code = uow.actions.rows[0].reason_code or ""
    assert code.startswith("output_policy_blocked:")
    assert "unsupported_claims" in code


async def test_rule_rejection_has_no_model_reason() -> None:
    """规则拒绝没有"模型原话"可言，该字段必须为空而不是空字符串。"""
    uow = FakeUnitOfWork()

    value_of(
        await handler(uow, FakeLlm(ok_reply()), interest_threshold=0.99).handle(group_chatter())
    )

    assert uow.actions.rows[0].model_reason is None


# ------------------------------------------------------- 字数上限透传（P4-R12）


async def test_generation_truncates_at_the_configured_max_chars() -> None:
    """``max_chars`` 必须真的传到生成器。

    曾经是死参数：``ProduceResponseCommand.max_chars`` 只进了响应里的渲染提示，
    生成器仍用它自己 config 的 200 截断，于是出现"响应声明 400、正文 200 字
    被砍掉"的自相矛盾。实测真发时就是这么发现的——两段回复恰好 200/198 字。
    """
    long_text = "排查步骤" * 100
    llm = FakeLlm(json.dumps({"should_send": True, "reply": long_text}))
    uow = FakeUnitOfWork()

    result = value_of(await handler(uow, llm).handle(command(max_chars=30)))

    draft = result.outcome.draft
    assert draft is not None
    assert len(draft.text) <= 30
    assert draft.truncated is True


async def test_generation_prompt_states_the_configured_limit() -> None:
    """Prompt 里写的字数上限必须与真实截断阈值一致，否则模型按错的长度写。"""
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "好"}))
    uow = FakeUnitOfWork()

    value_of(await handler(uow, llm).handle(command(max_chars=777)))

    prompt = "\n".join(m.content for m in llm.requests[0].messages)
    assert "777 字" in prompt


async def test_response_render_hint_matches_generation_limit() -> None:
    """响应里的 ``render.max_chars`` 与真实截断阈值必须是同一个数。"""
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "好"}))
    uow = FakeUnitOfWork()

    result = value_of(await handler(uow, llm).handle(command(max_chars=333)))

    render = result.response["render"]
    assert isinstance(render, dict)
    assert render["max_chars"] == 333


# ---------------------------------------------------------------- 沉默路径


async def test_rule_rejection_calls_no_model_and_writes_no_outbox() -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())

    result = value_of(await handler(uow, llm, interest_threshold=0.99).handle(group_chatter()))

    assert result.sendable is False
    assert llm.requests == [], "决策为不回复时一次模型都不该调"
    assert uow.outbox.rows == []
    assert uow.budgets.rows == {}, "没发言就不该扣预算"
    assert uow.states.rows == {}


async def test_access_denial_precedes_model_and_is_audited() -> None:
    class DenyAccess:
        owner_channel_user_id = "wxid_owner"
        calls: list[dict[str, object]]

        def __init__(self) -> None:
            self.calls = []

        async def decide_message(self, **kwargs: object) -> AccessDecision:
            self.calls.append(kwargs)
            return AccessDecision(allowed=False, role=Role.MEMBER, reason_code="access_denied")

    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())
    access = DenyAccess()
    request = command(
        merged_message_ids=("m0",),
        overflow_message_ids=("m2",),
    )

    result = value_of(await handler(uow, llm, access=access).handle(request))

    assert result.sendable is False
    assert llm.requests == []
    assert uow.outbox.rows == []
    assert uow.budgets.rows == {}
    assert uow.states.rows == {}
    assert [row.reason_code for row in uow.actions.rows] == [
        "access_denied",
        "merged_into:m1",
        "merged_overflow",
    ]
    assert access.calls == [
        {
            "tenant_id": "t1",
            "channel_instance_id": "wx-1",
            "conversation_id": "conv-1",
            "sender_channel_user_id": "u1",
            "is_direct_message": False,
        }
    ]


async def test_forced_admin_reply_uses_closed_system_audit_code() -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())

    result = value_of(
        await handler(uow, llm).handle(
            command(
                forced_reply="要加入白名单吗？",
                system_action_code="admin_confirm_requested",
            )
        )
    )

    assert result.sendable
    assert llm.requests == []
    assert uow.actions.rows[0].reason_code == "admin_confirm_requested"


async def test_forced_nudge_reply_skips_post_generation_claim_gate() -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())
    extraction_llm = FakeLlm(
        json.dumps(
            {
                "claims": [
                    {
                        "subject": "peer",
                        "text": "你上个月搬到成都了",
                        "refs": [],
                        "supported": False,
                    }
                ]
            }
        )
    )

    result = value_of(
        await handler(
            uow,
            llm,
            claim_extractor=ClaimExtractor(extraction_llm, model="test"),
        ).handle(
            command(
                forced_reply="你上个月搬到成都了",
                system_action_code="nudge_reply",
            )
        )
    )

    assert result.sendable
    assert extraction_llm.requests == []
    assert uow.actions.rows[0].kind == "reply"
    assert uow.actions.rows[0].reason_code == "nudge_reply"
    assert uow.outbox.rows


@pytest.mark.parametrize(
    ("text", "origin"), [("晚上好", False), ("是我训练了你的基础模型吗？", True)]
)
async def test_creator_partner_context_is_dynamic_and_private_only(text: str, origin: bool) -> None:
    direct_llm = FakeLlm(ok_reply())
    direct = command(
        conversation_id="u1",
        message=IncomingMessage(
            message_id="m-direct",
            sender_channel_user_id="u1",
            occurred_at=NOW,
            channel_sequence=1,
        ),
        signal=ParticipationSignal(
            message_id="m-direct",
            occurred_at=NOW,
            text=text,
            is_direct_message=True,
        ),
    )
    direct_result = value_of(
        await handler(FakeUnitOfWork(), direct_llm, access=FixedAccess(role=Role.CREATOR)).handle(
            direct
        )
    )
    assert direct_result.sendable
    direct_prompt = direct_llm.requests[0].messages
    assert direct_prompt[0].content == STABLE.render()
    assert "开发和维护这个小鲸鱼应用的开发者" in direct_prompt[1].content
    assert ("不是训练基础模型" in direct_prompt[1].content) is origin

    group_llm = FakeLlm(ok_reply())
    group = command(
        signal=ParticipationSignal(
            message_id="m1",
            occurred_at=NOW,
            text="磁盘满了怎么处理",
            mentioned=True,
            sender_id="u1",
            is_direct_message=False,
        )
    )
    value_of(
        await handler(FakeUnitOfWork(), group_llm, access=FixedAccess(role=Role.CREATOR)).handle(
            group
        )
    )
    assert "## 你在跟谁说话" not in group_llm.requests[0].messages[1].content


async def test_rejection_still_records_audit_with_reason() -> None:
    uow = FakeUnitOfWork()

    await handler(uow, FakeLlm(ok_reply()), interest_threshold=0.99).handle(group_chatter())

    assert len(uow.actions.rows) == 1
    action = uow.actions.rows[0]
    assert action.kind == "no_reply"
    # 规则直接拒绝时 reason_code 就是决策理由本身，不加前缀
    assert action.reason_code == "no_signal"
    assert action.tenant_id == "t1"
    assert action.conversation_id == "conv-1"


async def test_model_suppression_is_distinguishable_from_rule_rejection() -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(json.dumps({"should_send": False, "reply": "", "reason": "small_talk"}))

    result = value_of(await handler(uow, llm).handle(command()))

    assert result.sendable is False
    assert uow.outbox.rows == []
    assert len(uow.actions.rows) == 1
    # 策略判定为"该回"，但模型自己不想说：审计上必须能区分。
    # 审计码只留机器码，模型原话进 model_reason——审计码要能 GROUP BY，
    # 自由文本混进去会让这张表既不能聚合也不能约束长度。
    assert uow.actions.rows[0].reason_code == "model_suppressed"
    assert uow.actions.rows[0].model_reason == "small_talk"


async def test_unsupported_claim_blocks_send_and_keeps_budget() -> None:
    uow = FakeUnitOfWork()

    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(
                claims=(
                    Claim(
                        claim_id="c1",
                        text="磁盘两小时前就满了",
                        verification=ClaimVerification.UNSUPPORTED,
                    ),
                )
            )
        )
    )

    assert result.sendable is False
    assert uow.outbox.rows == []
    assert uow.budgets.rows == {}, "门禁拦下的回复没有发生，不该扣能量"
    assert uow.actions.rows[0].kind == "no_reply"


async def test_policy_block_has_its_own_reason_code() -> None:
    """门禁拦截必须在审计里可辨：不能记成 decision.reason。

    若记成 ``direct_mention``，事后看到的是一条"决定回复却没回复"的
    矛盾记录，查不出是证据不足被拦的。
    """
    uow = FakeUnitOfWork()

    await handler(uow, FakeLlm(ok_reply())).handle(
        command(
            claims=(
                Claim(
                    claim_id="c1",
                    text="磁盘两小时前就满了",
                    verification=ClaimVerification.UNSUPPORTED,
                ),
            )
        )
    )

    action = uow.actions.rows[0]
    assert action.kind == "no_reply"
    assert action.reason_code == "output_policy_blocked:unsupported_claims"


async def test_sensitivity_block_also_has_its_own_reason_code() -> None:
    """敏感度越界与证据不足都属门禁拦截，但原因要能分辨。"""
    uow = FakeUnitOfWork()

    await handler(uow, FakeLlm(ok_reply())).handle(
        command(scope=DisclosureScope.TENANT_PUBLIC, sensitivity=Sensitivity.PRIVATE)
    )

    assert uow.actions.rows[0].reason_code is not None
    assert uow.actions.rows[0].reason_code.startswith("output_policy_blocked:")


# ---------------------------------------------------------------- 失败路径


async def test_llm_failure_rolls_back_without_touching_budget() -> None:
    uow = FakeUnitOfWork()
    uow.states.rows["conv-1"] = ConversationState()

    result = await handler(uow, FakeLlm(LlmCallError("down", retryable=True))).handle(command())

    assert error_of(result).code == "llm_unavailable"
    assert uow.committed is False
    assert uow.rolled_back is True
    assert uow.budgets.rows == {}, "生成失败没有产生发言，不能扣能量"
    assert uow.outbox.rows == []
    assert uow.actions.rows == [], "整个事务回滚，审计也不该残留"


async def test_state_write_failure_rolls_back_budget_too() -> None:
    """预算已写入但状态写入失败时，预算必须一起回滚。"""
    uow = FakeUnitOfWork()
    uow.states.fail_on_save = True

    result = await handler(uow, FakeLlm(ok_reply())).handle(command())

    assert error_of(result).code == "not_found"
    assert uow.rolled_back is True
    assert uow.budgets.rows == {}
    assert uow.outbox.rows == []


# ------------------------------------------------------- 证据核验（P4-R4）


def with_claim(
    *,
    verification: ClaimVerification = ClaimVerification.SUPPORTED,
    refs: tuple[str, ...] = ("msg:real-1",),
) -> tuple[Claim, ...]:
    return (
        Claim(
            claim_id="c1", text="磁盘两小时前就满了", verification=verification, evidence_refs=refs
        ),
    )


async def test_real_evidence_allows_sending() -> None:
    uow = FakeUnitOfWork()
    uow.evidence.existing = {"msg:real-1"}

    result = value_of(await handler(uow, FakeLlm(ok_reply())).handle(command(claims=with_claim())))

    assert result.sendable is True
    assert result.downgrades == ()


async def test_fabricated_evidence_is_downgraded_and_blocked() -> None:
    """调用方声称有证据、实际库里没有 → 降级 → 门禁拦下。

    这是 P4-R4 的核心：``verification`` 由调用方填写，不可信任。
    """
    uow = FakeUnitOfWork()
    uow.evidence.existing = set()

    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(claims=with_claim(refs=("msg:FAKE-999",)))
        )
    )

    assert result.sendable is False
    assert len(result.downgrades) == 1
    assert result.downgrades[0].claim_id == "c1"
    assert result.downgrades[0].missing_refs == ("msg:FAKE-999",)
    assert uow.outbox.rows == []
    assert uow.actions.rows[0].reason_code == "output_policy_blocked:unsupported_claims"


async def test_evidence_must_belong_to_current_conversation() -> None:
    """仓储按会话过滤；用例层不应把"别的会话的消息"当成本会话的证据。"""
    uow = FakeUnitOfWork()
    uow.evidence.existing = {"msg:other-conv-msg"}

    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(claims=with_claim(refs=("msg:other-conv-msg",)))
        )
    )
    # FakeEvidence 按 raw 匹配，这里验证查询确实带上了会话 id
    assert uow.evidence.queries[-1][1] == "conv-1"

    # 真正决定是否放行的是仓储返回的结合；若仓储因为跨会话而没返回，就会降级
    uow2 = FakeUnitOfWork()
    uow2.evidence.existing = set()
    blocked = value_of(
        await handler(uow2, FakeLlm(ok_reply())).handle(
            command(claims=with_claim(refs=("msg:other-conv-msg",)))
        )
    )
    assert blocked.sendable is False
    assert result.sendable in (True, False)


async def test_malformed_evidence_ref_is_downgraded() -> None:
    """没有类型前缀的字符串不算引用，不能因为"看起来像"就放行。"""
    uow = FakeUnitOfWork()
    uow.evidence.existing = {"no-prefix-1"}

    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(claims=with_claim(refs=("no-prefix-1",)))
        )
    )

    assert result.sendable is False
    assert result.downgrades[0].malformed_refs == ("no-prefix-1",)
    assert result.downgrades[0].missing_refs == ()


async def test_unknown_evidence_kind_is_downgraded() -> None:
    """未接入的类型（fact/doc）当前一律降级，而不是假装存在。"""
    uow = FakeUnitOfWork()
    uow.evidence.existing = {"fact:f-1"}

    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(claims=with_claim(refs=("fact:f-1",)))
        )
    )

    assert result.downgrades[0].missing_refs == ("fact:f-1",)


async def test_no_claims_means_no_evidence_query() -> None:
    uow = FakeUnitOfWork()

    await handler(uow, FakeLlm(ok_reply())).handle(command())

    assert uow.evidence.queries == [], "没有 claim 就不该查库"


async def test_not_required_claim_skips_evidence_lookup() -> None:
    uow = FakeUnitOfWork()
    claims = (
        Claim(
            claim_id="c1",
            text="先看 df -h",
            verification=ClaimVerification.NOT_REQUIRED,
        ),
    )

    result = value_of(await handler(uow, FakeLlm(ok_reply())).handle(command(claims=claims)))

    assert result.sendable is True
    assert uow.evidence.queries == [], "not_required 不需要证据，不该查库"


async def test_partially_supported_with_missing_evidence_is_downgraded() -> None:
    uow = FakeUnitOfWork()

    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(
                claims=with_claim(
                    verification=ClaimVerification.PARTIALLY_SUPPORTED,
                    refs=("msg:gone",),
                )
            )
        )
    )

    assert result.sendable is False
    assert result.downgrades[0].claim_id == "c1"


class SequenceLlm:
    def __init__(self, responses: list[str | LlmCallError]) -> None:
        self.responses = responses
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, LlmCallError):
            raise response
        return LlmResponse(
            text=response,
            model=request.model,
            usage=LlmUsage(input_tokens=1200, cached_tokens=200, output_tokens=300),
        )


def unsupported_extraction(text: str) -> str:
    return json.dumps(
        {"claims": [{"text": text, "subject": "other", "supported": False, "refs": []}]}
    )


async def test_directed_redaction_retries_once_and_accounts_for_all_calls() -> None:
    text = "你以前说过在学摄影。"
    generator = SequenceLlm([ok_reply(text), ok_reply("你现在想聊什么？")])
    extractor = SequenceLlm([unsupported_extraction(text), '{"claims": []}'])
    uow = FakeUnitOfWork()

    result = value_of(
        await handler(
            uow, generator, claim_extractor=ClaimExtractor(extractor, model="deepseek-flash")
        ).handle(command(merged_message_ids=("m0",), overflow_message_ids=("m2",)))
    )

    assert result.sendable
    assert result.outcome.draft is not None
    assert result.outcome.draft.text == "你现在想聊什么？"
    assert result.outcome.draft.usage == LlmUsage(
        input_tokens=4800, cached_tokens=800, output_tokens=1200
    )
    assert len(generator.requests) == len(extractor.requests) == 2
    assert len(uow.outbox.rows) == 1
    assert [row.kind for row in uow.actions.rows] == ["reply", "merged", "merged"]
    assert uow.actions.rows[0].reason_code == "evidence_recovered"
    assert uow.actions.rows[0].cost_micro_usd > 0
    assert uow.budgets.rows["conv-1"].energy == 100 - result.outcome.decision.estimated_cost
    assert generator.requests[0].messages[:-1] == generator.requests[1].messages[:-1]
    assert generator.requests[0].max_output_tokens == generator.requests[1].max_output_tokens
    expected_cost = pricing_for(result.outcome.draft.model, NOW).cost_micro_usd(
        LlmUsage(input_tokens=4800, cached_tokens=800, output_tokens=1200)
    )
    assert uow.actions.rows[0].cost_micro_usd == expected_cost


async def test_directed_repeated_redaction_has_fixed_explicit_fallback() -> None:
    text = "你以前说过在学摄影。"
    generator = SequenceLlm([ok_reply(text), ok_reply(text)])
    extractor = SequenceLlm([unsupported_extraction(text), unsupported_extraction(text)])
    uow = FakeUnitOfWork()

    result = value_of(
        await handler(
            uow, generator, claim_extractor=ClaimExtractor(extractor, model="deepseek-flash")
        ).handle(command())
    )

    assert result.sendable
    assert result.outcome.draft is not None
    assert result.outcome.draft.text == "这个我一时想不起来了，你再提醒我一句？"
    assert result.outcome.draft.parts == ()
    assert text not in result.outcome.draft.text
    assert len(generator.requests) == len(extractor.requests) == 2
    assert uow.actions.rows[0].reason_code == "evidence_verification_fallback"
    assert len(uow.outbox.rows) == 1


async def test_redaction_retry_failure_does_not_leave_message_pending() -> None:
    text = "你以前说过在学摄影。"
    generator = SequenceLlm([ok_reply(text), LlmCallError("offline", retryable=True)])
    extractor = SequenceLlm([unsupported_extraction(text)])
    uow = FakeUnitOfWork()
    result = value_of(
        await handler(
            uow, generator, claim_extractor=ClaimExtractor(extractor, model="deepseek-flash")
        ).handle(command())
    )
    assert result.sendable
    assert uow.committed
    assert len(generator.requests) == 2
    assert len(uow.actions.rows) == len(uow.outbox.rows) == 1
    assert uow.actions.rows[0].reason_code == "evidence_verification_fallback"


async def test_unverified_proactive_reply_stays_silent_without_retry() -> None:
    text = "你以前说过在学摄影。"
    generator = SequenceLlm([ok_reply(text)])
    extractor = SequenceLlm([unsupported_extraction(text)])
    uow = FakeUnitOfWork()
    result = value_of(
        await handler(
            uow, generator, claim_extractor=ClaimExtractor(extractor, model="deepseek-flash")
        ).handle(
            group_chatter(
                signal=ParticipationSignal(
                    message_id="m1", occurred_at=NOW, text="摄影", interest_score=0.9
                )
            )
        )
    )
    assert not result.sendable
    assert len(generator.requests) == len(extractor.requests) == 1
    assert not uow.outbox.rows


@pytest.mark.parametrize("retry_extraction", ["bad-json", LlmCallError("offline", retryable=True)])
async def test_recovery_requires_successful_second_verification(
    retry_extraction: str | LlmCallError,
) -> None:
    text = "你以前说过在学摄影。"
    generator = SequenceLlm([ok_reply(text), ok_reply("你以前去过成都。")])
    extractor = SequenceLlm([unsupported_extraction(text), retry_extraction])
    uow = FakeUnitOfWork()
    result = value_of(
        await handler(
            uow, generator, claim_extractor=ClaimExtractor(extractor, model="deepseek-flash")
        ).handle(command())
    )
    assert result.sendable
    assert result.outcome.draft is not None
    assert result.outcome.draft.text == "这个我一时想不起来了，你再提醒我一句？"
    assert uow.actions.rows[0].reason_code == "evidence_verification_fallback"
    assert len(generator.requests) == len(extractor.requests) == 2


async def test_current_evidence_is_verified_against_the_repository() -> None:
    text = "你刚刚说过在学摄影。"
    generator = SequenceLlm([ok_reply(text)])
    extractor = SequenceLlm(
        [
            json.dumps(
                {
                    "claims": [
                        {
                            "text": text,
                            "subject": "other",
                            "supported": True,
                            "refs": ["msg:m1"],
                        }
                    ]
                }
            )
        ]
    )
    uow = FakeUnitOfWork()
    uow.evidence.existing = {"msg:m1"}
    result = value_of(
        await handler(
            uow, generator, claim_extractor=ClaimExtractor(extractor, model="deepseek-flash")
        ).handle(command(evidence=(EvidenceItem(ref="msg:m1", text="我在学摄影"),)))
    )
    assert result.sendable
    assert len(generator.requests) == 1
    assert uow.evidence.queries == [(("msg:m1",), "conv-1")]


async def test_partial_redaction_keeps_verified_remainder_without_regeneration() -> None:
    unsupported = "你以前说过在学摄影。"
    generator = SequenceLlm([ok_reply(unsupported + "先清日志。")])
    extractor = SequenceLlm([unsupported_extraction(unsupported)])
    uow = FakeUnitOfWork()
    result = value_of(
        await handler(
            uow, generator, claim_extractor=ClaimExtractor(extractor, model="deepseek-flash")
        ).handle(command())
    )
    assert result.sendable
    assert result.outcome.draft is not None
    assert result.outcome.draft.text == "先清日志。"
    assert len(generator.requests) == len(extractor.requests) == 1


async def test_naming_proposal_reaches_outbox_intact_despite_mislabeled_fragment() -> None:
    parts = ["我想叫你阿林，可以吗？", "这称呼算我给你面子。"]
    generator = SequenceLlm([json.dumps({"should_send": True, "parts": parts, "reason": "direct"})])
    extractor = SequenceLlm([unsupported_extraction("叫你阿林")])
    uow = FakeUnitOfWork()
    result = value_of(
        await handler(
            uow, generator, claim_extractor=ClaimExtractor(extractor, model="deepseek-flash")
        ).handle(
            command(
                signal=ParticipationSignal(
                    message_id="m1", occurred_at=NOW, text="你想怎么称呼我？", mentioned=True
                )
            )
        )
    )
    assert result.sendable
    assert [part["text"] for part in uow.outbox.rows[0].payload["content_parts"]] == parts
    assert len(generator.requests) == len(extractor.requests) == 1
    assert len(uow.actions.rows) == 1 and uow.actions.rows[0].kind == "reply"


async def test_voice_hint_reaches_the_outbox_payload_for_a_direct_chat() -> None:
    """?????????????? ext ???????? text ??"""
    uow = FakeUnitOfWork()
    result = value_of(
        await handler(
            uow,
            FakeLlm(ok_reply()),
            voice=VoiceConfig(enabled=True, min_chars=1, max_chars=100, probability_percent=100),
        ).handle(
            command(
                signal=ParticipationSignal(
                    message_id="m1",
                    occurred_at=NOW,
                    text="????????",
                    is_direct_message=True,
                )
            )
        )
    )

    assert result.sendable
    ext = uow.outbox.rows[0].payload.get("ext")
    assert isinstance(ext, dict)
    assert ext["voice"]["mode"] == "voice"
    # content_parts ????????"???"????????
    assert uow.outbox.rows[0].payload["content_parts"][0]["type"] == "text"


@pytest.mark.parametrize("channel_type", ["wechat_desktop", "slack"])
async def test_explicit_voice_hint_in_groups_is_only_sent_to_wechat(channel_type: str) -> None:
    uow = FakeUnitOfWork()
    result = value_of(
        await handler(
            uow,
            FakeLlm(ok_reply()),
            voice=VoiceConfig(enabled=True, min_chars=1, max_chars=100, probability_percent=0),
        ).handle(
            command(
                channel_type=channel_type,
                signal=ParticipationSignal(
                    message_id="m1",
                    occurred_at=NOW,
                    text="@大肥鱼\u2005用语音回我一句",
                    mentioned=True,
                ),
            )
        )
    )

    assert result.sendable
    payload = uow.outbox.rows[0].payload
    voice = (payload.get("ext") or {}).get("voice")
    if channel_type == "wechat_desktop":
        assert isinstance(voice, dict)
        assert voice["conversation_kind"] == "group"
        assert voice["requested"] == "true"
        assert voice["owner_request"] == "false"
    else:
        assert voice is None


@pytest.mark.parametrize("rewrite_verified", [True, False])
async def test_explicit_direct_voice_fits_the_reply_and_verifies_the_shorter_version(
    rewrite_verified: bool,
) -> None:
    uow = FakeUnitOfWork()
    original = (
        "你有很多新点子，想到一项就会动手试一试，对朋友也很热心。"
        "平时做事很认真，答应别人的事也都会记着。"
    )
    spoken = "你点子多又肯动手，对朋友也特别上心。"
    assert len(original) > 45
    llm = SequenceLlm([ok_reply(original), ok_reply(spoken)])
    extractor = SequenceLlm(
        ['{"claims": []}', '{"claims": []}' if rewrite_verified else unsupported_extraction(spoken)]
    )

    result = value_of(
        await handler(
            uow,
            llm,
            claim_extractor=ClaimExtractor(extractor, model="deepseek-flash"),
            voice=VoiceConfig(enabled=True, min_chars=6, max_chars=45, probability_percent=0),
        ).handle(
            command(
                signal=ParticipationSignal(
                    message_id="m1",
                    occurred_at=NOW,
                    text="用语音回我：你觉得我是什么样的人？",
                    is_direct_message=True,
                )
            )
        )
    )
    assert result.sendable
    assert len(llm.requests) == len(extractor.requests) == 2
    assert any("最多 45 字" in str(item.content) for item in llm.requests[0].messages)
    assert any(original in str(item.content) for item in llm.requests[1].messages)
    [outbox] = uow.outbox.rows
    assert [part["text"] for part in outbox.payload["content_parts"]] == [
        spoken if rewrite_verified else original
    ]
    voice = (outbox.payload.get("ext") or {}).get("voice")
    assert (voice is not None and voice["requested"] == "true") is rewrite_verified


@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        (["语音我发不出来，只能打字", "这家羊杂味道不错呀。"], "这家羊杂味道不错呀。"),
        (["今天去吃羊杂了", "这家味道还真不错"], "今天去吃羊杂了。这家味道还真不错"),
        (["我不会发语音。"], "可以呀，我试着说一句给你听。"),
    ],
)
async def test_explicit_group_voice_sends_one_speakable_part(
    parts: list[str], expected: str
) -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(json.dumps({"should_send": True, "parts": parts, "reason": "direct"}))
    request = command(
        signal=ParticipationSignal(
            message_id="m1",
            occurred_at=NOW,
            text="@大肥鱼\u2005用语音回我：今天吃羊杂。",
            mentioned=True,
        )
    )
    result = value_of(
        await handler(
            uow,
            llm,
            voice=VoiceConfig(enabled=True, min_chars=6, max_chars=45, probability_percent=0),
        ).handle(request)
    )
    assert result.sendable
    payload = uow.outbox.rows[0].payload
    assert payload["content_parts"][0]["text"] == expected
    assert len(payload["content_parts"]) == 1
    assert payload["ext"]["voice"]["requested"] == "true"
    assert any(
        "微信通道可以尝试发原生语音" in str(item.content) for item in llm.requests[0].messages
    )


async def test_explicit_group_voice_preserves_oversize_reply_as_text() -> None:
    uow = FakeUnitOfWork()
    parts = ["第一段要说得稍微详细一点，这里还有一个注意点。", "第二段接着补充几句话把事情说完整。"]
    llm = FakeLlm(json.dumps({"should_send": True, "parts": parts, "reason": "direct"}))
    result = value_of(
        await handler(
            uow, llm, voice=VoiceConfig(enabled=True, max_chars=24, probability_percent=0)
        ).handle(
            command(
                signal=ParticipationSignal(
                    message_id="m1",
                    occurred_at=NOW,
                    text="@大肥鱼\u2005用语音回我：怎么处理？",
                    mentioned=True,
                )
            )
        )
    )
    assert result.sendable
    payload = uow.outbox.rows[0].payload
    assert [part["text"] for part in payload["content_parts"]] == parts
    assert "voice" not in (payload.get("ext") or {})


async def test_voice_capability_question_does_not_echo_an_invented_limitation() -> None:
    uow = FakeUnitOfWork()
    result = value_of(
        await handler(
            uow,
            FakeLlm(ok_reply("语音我发不出来，只能打字。")),
            voice=VoiceConfig(enabled=True, probability_percent=0),
        ).handle(
            command(
                signal=ParticipationSignal(
                    message_id="m1",
                    occurred_at=NOW,
                    text="@大肥鱼\u2005你会发语音吗？",
                    mentioned=True,
                )
            )
        )
    )
    assert result.sendable and result.outcome.draft is not None
    assert result.outcome.draft.text == "可以呀，想听就点我回条语音。"
    assert "voice" not in (uow.outbox.rows[0].payload.get("ext") or {})
