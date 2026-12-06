"""AutoReplyWorker 与入站信号提取的单元测试。

这里验证两件事：

* **信号从契约字段来，不从 ``ext`` 或猜测来**——@ 必须是精确命中 Agent 的
  channel_user_id，引用必须是被引用者等于 Agent；
* **worker 的失败方向是对的**——生成失败的消息不会被标成"已处理"，
  下一轮还会重试，而不是悄悄丢掉。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from nexus.modules.access.api import AccessAdminGate, AdminIntercept, AdminMessageContext
from nexus.modules.conversation.application.auto_reply import (
    AutoReplyConfig,
    AutoReplyWorker,
    MonthlyBudgetExceeded,
    addressed_label,
    derive_turn_context,
    render_history,
    select_interest_burst,
    select_turn,
    to_produce_command,
)
from nexus.modules.conversation.application.encounters import EncounterTracker
from nexus.modules.conversation.application.episode_memory import EpisodeRecall
from nexus.modules.conversation.application.nudge import NudgeDecision, NudgeResponder, NudgeVerdict
from nexus.modules.conversation.application.nudge_expression import NudgeExpression
from nexus.modules.conversation.application.ports import (
    EvidenceItem,
    HistoryCursor,
    HistoryMessage,
    PendingMessage,
    RecalledMessage,
    ReplyTurn,
)
from nexus.modules.conversation.application.preference import (
    PreferenceConfig,
    PreferenceSnapshot,
)
from nexus.modules.conversation.application.produce_response import (
    TURN_COVERED_REASON,
    ProduceResponseHandler,
    ProduceResponseResult,
)
from nexus.modules.conversation.application.prompt import DIRECT_RULES, GROUP_RULES
from nexus.modules.conversation.application.reply_pipeline import ReplyOutcome
from nexus.modules.conversation.domain.encounter import Encounter, IntroKind
from nexus.modules.conversation.domain.participation import (
    ParticipationDecision,
    ParticipationReason,
)
from nexus.modules.conversation.domain.preference import (
    Preference,
    PreferenceHit,
    PreferenceKind,
    PreferenceState,
)
from nexus.modules.conversation.domain.send_quota import (
    QuotaReason,
    SendKind,
    SendQuotaConfig,
    SendRecord,
)
from nexus.modules.conversation.domain.value_objects import ConversationKind
from nexus.shared.application.embedding import EmbeddingCallError
from nexus.shared.application.llm import LlmImage
from nexus.shared.application.media import ImageScope
from nexus.shared.application.result import Err, Ok
from nexus.shared.domain.errors import InvalidValueError, LlmUnavailableError
from nexus.shared.infra.tracing import InMemoryTracer

NOW = datetime(2026, 10, 31, 0, 30, tzinfo=UTC)
AGENT = "wxid_self"
CONFIG = AutoReplyConfig(
    agent_channel_user_id=AGENT,
    lookback_seconds=300,
    think_delay_seconds=(0.0, 0.0),
    # 单测里的 FixedClock 不前进，真等静默窗会变成 4×6 秒的真空转。
    # 需要验证聚合的用例显式传一个正数并配 SteppingClock。
    merge_quiet_seconds=0.0,
)


QUOTED = {
    "parts": [
        {"type": "quote", "quoted_text": "床前明月光，疑是地上霜", "quoted_sender_id": "u2"},
        {"type": "text", "text": "你给我记住吗"},
    ],
    "mentions": [],
}


def test_quoted_text_does_not_pollute_the_signal_text() -> None:
    """引用内容必须单独送，不能并进 ``signal.text``。

    ``signal.text`` 驱动参与决策、敌意计数、群控判定、记忆抽取；
    把引用内容混进去，“他引用了别人骂人的话”会被算成他自己在骂。
    """
    command = to_produce_command(pending(content=QUOTED), config=CONFIG)

    assert command.signal.text == "你给我记住吗"
    assert "床前明月光" in command.quoted


def test_quote_placeholder_is_ignored() -> None:
    """通道读不到被引用内容时写的占位对模型没信息量，还会诱导它去讨论占位。"""
    content = {
        "parts": [
            {"type": "quote", "quoted_text": "[引用了一个表情]", "quoted_sender_id": "u2"},
            {"type": "text", "text": "这个很好笑"},
        ],
        "mentions": [],
    }
    assert to_produce_command(pending(content=content), config=CONFIG).quoted == ""


def test_batch_quotes_are_collected_in_order() -> None:
    first = pending(message_id="conv-1:1", content=QUOTED)
    second = pending(
        message_id="conv-1:2",
        content={
            "parts": [
                {"type": "quote", "quoted_text": "第二段被引用的话", "quoted_sender_id": "u2"},
                {"type": "text", "text": "这个呢"},
            ],
            "mentions": [],
        },
    )
    command = to_produce_command(second, config=CONFIG, batch=(first,), batch_text="abc")

    assert "床前明月光" in command.quoted
    assert "第二段被引用的话" in command.quoted


def test_tool_context_is_built_only_when_memory_tools_are_enabled() -> None:
    """G1 工具上下文的开关门控。

    开关关掉时必须是 ``None``：生成器靠它判断要不要走工具循环，
    否则"回滚开关"只是个装饰。
    """
    plain = to_produce_command(pending(), config=CONFIG)
    assert plain.tool_context is None

    enabled = AutoReplyConfig(
        agent_channel_user_id=AGENT,
        lookback_seconds=300,
        think_delay_seconds=(0.0, 0.0),
        merge_quiet_seconds=0.0,
        memory_tools_enabled=True,
    )
    command = to_produce_command(pending(), config=enabled)
    ctx = command.tool_context
    assert ctx is not None
    # 可见范围必须带上——越权保护靠它，不靠提示词。
    assert ctx.conversation_id == "conv-1"
    assert ctx.asker_channel_user_id == "u1"
    assert ctx.agent_id == AGENT
    assert ctx.direct is False


def test_auto_reply_marks_responses_for_source_preflight_only_when_enabled() -> None:
    message = pending(conversation_kind=ConversationKind.DIRECT)

    assert not to_produce_command(message, config=CONFIG).memory_source_fence_required
    fenced_command = to_produce_command(
        message,
        config=replace(CONFIG, memory_corrections_enabled=True),
        memory_source_refs=("msg:memory-source",),
    )
    assert fenced_command.memory_source_fence_required
    assert fenced_command.memory_source_refs == ("msg:memory-source", f"msg:{message.message_id}")


async def test_vision_image_waits_for_following_text_and_keeps_batch_head_cursor() -> None:
    clock = SteppingClock()
    photo = pending(
        conversation_kind=ConversationKind.DIRECT,
        content={"parts": [{"type": "image", "media_ref": "image:test"}]},
    )
    source = FakeSource(rows=[photo])
    producer = FakeProduce(result=sendable())
    sleeps: list[float] = []

    async def advance(seconds: float) -> None:
        clock.advance(seconds)
        sleeps.append(seconds)
        if len(source.rows) == 1:
            source.rows.append(
                pending(
                    message_id="conv-1:2",
                    conversation_kind=ConversationKind.DIRECT,
                    occurred_at=clock.now(),
                    channel_sequence=2,
                    content={"parts": [{"type": "text", "text": "这张截图的错误是什么意思"}]},
                )
            )

    class Images:
        def __init__(self) -> None:
            self.scopes: list[ImageScope] = []

        async def read(self, ref: str, scope: ImageScope, *, at: datetime) -> LlmImage:
            self.scopes.append(scope)
            return LlmImage(
                source_message_id=scope.message_id,
                media_ref=ref,
                mime_type="image/png",
                data=b"synthetic",
            )

        async def save(self, scope: ImageScope, data: bytes, *, at: datetime) -> Any:
            raise AssertionError("worker must only read uploaded media")

    images = Images()
    history = FakeHistory()
    auto = AutoReplyWorker(
        source=source,
        history=history,
        produce=cast(ProduceResponseHandler, producer),
        clock=clock,
        config=replace(CONFIG, vision_enabled=True, merge_quiet_seconds=6.0),
        sleep=advance,
        image_store=images,
    )
    result = await auto.run_once()
    assert result.replied
    assert sleeps == [6.0, 6.0]
    command = producer.commands[0]
    assert command.message.message_id == "conv-1:2"
    assert command.merged_message_ids == ("conv-1:1",)
    assert command.images[0].source_message_id == "conv-1:1"
    assert "截图的错误" in command.signal.text
    assert history.calls[0]["cursor"].message_id == "conv-1:1"
    assert images.scopes[0].sender_channel_user_id == "u1"
    assert "msg:conv-1:1" in {item.ref for item in command.evidence}


async def test_single_text_follow_up_loads_same_sender_recent_image() -> None:
    from unittest.mock import AsyncMock

    message = pending(
        message_id="conv-1:2",
        conversation_kind=ConversationKind.DIRECT,
        content={"parts": [{"type": "text", "text": "这张图是什么意思"}]},
    )
    history = FakeHistory(
        rows=[
            HistoryMessage(
                message_id="conv-1:1",
                sender_channel_user_id="u1",
                occurred_at=NOW - timedelta(seconds=30),
                content={"parts": [{"type": "image", "media_ref": "image:previous"}]},
            ),
        ]
    )
    images = AsyncMock()
    images.read.return_value = LlmImage(
        source_message_id="conv-1:1",
        media_ref="image:previous",
        mime_type="image/png",
        data=b"synthetic",
    )
    producer = FakeProduce(result=sendable())
    auto = AutoReplyWorker(
        source=FakeSource(rows=[message]),
        history=history,
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=replace(CONFIG, vision_enabled=True),
        image_store=images,
    )
    assert (await auto.run_once()).replied
    assert producer.commands[0].images[0].source_message_id == "conv-1:1"
    assert images.read.call_args.args[0] == "image:previous"
    assert history.calls[0]["cursor"].message_id == "conv-1:2"


class FixedClock:
    def now(self) -> datetime:
        return NOW


class SteppingClock:
    """随 sleep 前进的时钟。

    聚合等待靠"消息年龄"判断该不该继续等，而消息年龄是**时钟减去 occurred_at**。
    用 FixedClock 测它只会原地转满轮数，既慢又测不出真实行为。
    """

    def __init__(self, start: datetime = NOW) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=seconds)


# ---------------------------------------------------------------- 测试替身


@dataclass
class FakeSource:
    rows: list[PendingMessage] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def find_pending(
        self,
        *,
        since: datetime,
        exclude_sender: str | None,
        limit: int,
    ) -> Sequence[PendingMessage]:
        self.calls.append({"since": since, "exclude_sender": exclude_sender, "limit": limit})
        return self.rows[:limit]

    async def find_open_threads(self, *, since: datetime, limit: int) -> Sequence[PendingMessage]:
        self.calls.append({"open_threads_since": since, "limit": limit})
        return []


@dataclass
class FakeProduce:
    result: Any = None
    commands: list[Any] = field(default_factory=list)
    abandoned: list[str] = field(default_factory=list)

    async def handle(self, command: Any) -> Any:
        self.commands.append(command)
        return self.result

    async def abandon(self, command: Any, *, reason_code: str) -> None:
        self.abandoned.append(reason_code)


class FakeEpisodes:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def protect(self, item: PendingMessage) -> None:
        self.events.append("protect")

    async def recall(self, item: PendingMessage, *, now: datetime, limit: int = 5) -> EpisodeRecall:
        self.events.append("recall")
        return EpisodeRecall(
            text="本人说过的经历：昨晚吃火锅",
            evidence=(EvidenceItem(ref="episode:e1", text="昨晚吃火锅"),),
        )

    async def observe(
        self, item: PendingMessage, *, history: Sequence[HistoryMessage], now: datetime
    ) -> None:
        self.events.append("observe")


async def test_episode_recall_and_evidence_are_both_wired_with_privacy_first() -> None:
    episodes = FakeEpisodes()
    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pending()]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=CONFIG,
        episodes=episodes,
    )
    await subject.run_once()
    command = producer.commands[0]
    assert "昨晚吃火锅" in command.recalled_messages
    assert "episode:e1" in {item.ref for item in command.evidence}
    assert episodes.events == ["protect", "recall", "observe"]


async def test_worker_traces_delays_reads_and_post_commit_enhancements_separately() -> None:
    tracer = InMemoryTracer()
    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pending()]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=CONFIG,
        episodes=FakeEpisodes(),
        tracer=tracer,
    )
    tick = await subject.run_once()
    assert tick.replied
    root = tracer.named("conversation.turn")[0]
    assert root.attributes["message_id"] == pending().message_id
    assert root.attributes["replied"] is True
    names = [span.name for span in tracer.spans]
    # 拟人延迟已经搬到 ``ReplyPipeline``（只在"确定要说话"之后付），所以这里
    # 不再有 ``conversation.think_delay``；它的顺序由 ``test_reply_pipeline``
    # 那组用例守着。
    assert names.index("conversation.aggregate") < names.index("conversation.history")
    assert names.index("conversation.history") < names.index("conversation.episode_observe")
    assert names.index("conversation.memory_read") < names.index("conversation.memory_observe")
    assert tracer.named("conversation.message_recall")
    assert tracer.named("conversation.message_index")
    assert tracer.named("conversation.reflect")


async def test_reconcile_shadow_failure_never_breaks_the_tick() -> None:
    """影子只是观测：快照查询炸了也必须照常回复。

    真接上之后，这条路径会在每次决策里多读一次 ``_pending_snapshot``；
    它要是有任何机会把主流程带崩，"观测"就成了新的故障源。
    """

    class ExplodingSource(FakeSource):
        async def find_pending(self, *, since, exclude_sender, limit):  # type: ignore[no-untyped-def]
            self.calls.append({"since": since, "exclude_sender": exclude_sender, "limit": limit})
            # 第 1 次是 run_once 的扫描，第 2 次是 ``_resolve_turn`` 的快照，
            # 第 3 次才是影子里的那一读——只让最后一次炸。
            if len(self.calls) > 2:
                raise RuntimeError("快照查询炸了")
            return self.rows[:limit]

    produce = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=ExplodingSource(rows=[pending()]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, produce),
        clock=FixedClock(),
        config=replace(CONFIG, reconcile_shadow=True),
    )

    tick = await subject.run_once()

    assert tick.replied is True
    assert len(produce.commands) == 1


def pending(**overrides: object) -> PendingMessage:
    base: dict[str, object] = {
        "message_id": "conv-1:1",
        "conversation_id": "conv-1",
        "tenant_id": "t1",
        "workspace_id": "w1",
        "channel_type": "wechat_desktop",
        "channel_instance_id": "wx-1",
        "conversation_kind": ConversationKind.GROUP,
        "sender_channel_user_id": "u1",
        "occurred_at": NOW,
        "content": {"parts": [{"type": "text", "text": "磁盘满了怎么处理"}], "mentions": []},
    }
    base.update(overrides)
    return PendingMessage(**base)  # type: ignore[arg-type]


def outcome(*, should_reply: bool, reason: ParticipationReason) -> ReplyOutcome:
    return ReplyOutcome(
        decision=ParticipationDecision(
            should_reply=should_reply,
            reason=reason,
            message_id="conv-1:1",
            estimated_cost=5,
            confidence=1.0,
        )
    )


def sendable(reason: ParticipationReason = ParticipationReason.DIRECT_MENTION) -> Ok[Any]:
    return Ok(
        ProduceResponseResult(
            outcome=outcome(should_reply=True, reason=reason),
            response={"action": "reply"},
            sendable=True,
        )
    )


def silent() -> Ok[Any]:
    return Ok(
        ProduceResponseResult(
            outcome=outcome(should_reply=False, reason=ParticipationReason.NO_SIGNAL),
            response={"action": "no_reply"},
            sendable=False,
        )
    )


@dataclass
class FakeDisplayNames:
    names_by_id: dict[str, str] = field(default_factory=dict)

    async def names(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        channel_user_ids: Sequence[str],
    ) -> dict[str, str]:
        return {
            user_id: self.names_by_id[user_id]
            for user_id in channel_user_ids
            if user_id in self.names_by_id
        }


@dataclass
class FakeHistory:
    rows: list[HistoryMessage] = field(default_factory=list)
    replies: list[ReplyTurn] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    error: Exception | None = None
    reply_error: Exception | None = None
    #: 近 30 天说过话的人（真 @ 的候选来源）。默认空 = 只有历史里的发言人可用。
    speakers: list[str] = field(default_factory=list)
    speaker_error: Exception | None = None

    async def recent_speakers(
        self, *, conversation_id: str, since: datetime, limit: int
    ) -> Sequence[str]:
        if self.speaker_error is not None:
            raise self.speaker_error
        return self.speakers[:limit]

    async def recent_reply_turns(
        self, *, conversation_id: str, cursor: HistoryCursor, since: datetime, limit: int
    ) -> Sequence[ReplyTurn]:
        if self.reply_error is not None:
            raise self.reply_error
        return self.replies[-limit:]

    async def recent_messages(
        self,
        *,
        conversation_id: str,
        cursor: HistoryCursor,
        limit: int,
    ) -> Sequence[HistoryMessage]:
        self.calls.append(
            {
                "conversation_id": conversation_id,
                "cursor": cursor,
                "limit": limit,
            }
        )
        if self.error is not None:
            raise self.error
        return self.rows


def worker(
    source: FakeSource,
    produce: FakeProduce,
    config: AutoReplyConfig = CONFIG,
    history: FakeHistory | None = None,
    recall: Any = None,
    forget_gate: Any = None,
    commitments: Any = None,
    memory: Any = None,
    memory_corrector: Any = None,
    reflection: Any = None,
    episodes: Any = None,
    encounters: Any = None,
    display_names: Any = None,
    knowledge: Any = None,
    learning_policy: Any = None,
    personal_memory: Any = None,
) -> AutoReplyWorker:
    return AutoReplyWorker(
        source=source,
        history=history or FakeHistory(),
        produce=cast(ProduceResponseHandler, produce),
        clock=FixedClock(),
        config=config,
        recall=recall,
        forget_gate=forget_gate,
        commitments=commitments,
        memory=memory,
        memory_corrector=memory_corrector,
        reflection=reflection,
        episodes=episodes,
        encounters=encounters,
        display_names=display_names,
        knowledge=knowledge,
        learning_policy=learning_policy,
        personal_memory=personal_memory,
    )


@dataclass
class FakeMemoryCorrector:
    calls: list[dict[str, Any]] = field(default_factory=list)
    error: Exception | None = None
    source_snapshot_error: Exception | None = None
    source_snapshots: list[tuple[str, ...]] = field(default_factory=list)

    async def source_message_ids(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        include_sensitive: bool,
    ) -> tuple[str, ...]:
        if self.source_snapshot_error is not None:
            raise self.source_snapshot_error
        if self.source_snapshots:
            return self.source_snapshots.pop(0)
        return ()

    async def invalidate_source(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        source_message_id: str,
        correction_message_id: str,
        at: datetime,
    ) -> int:
        self.calls.append(
            {
                "tenant_id": tenant_id,
                "channel_type": channel_type,
                "channel_instance_id": channel_instance_id,
                "channel_user_id": channel_user_id,
                "source_message_id": source_message_id,
                "correction_message_id": correction_message_id,
                "at": at,
            }
        )
        if self.error is not None:
            raise self.error
        return 1


async def test_explicit_self_quoted_correction_fences_source_before_prompting() -> None:
    old_source = HistoryMessage(
        message_id="conv-1:old",
        sender_channel_user_id="u1",
        occurred_at=NOW - timedelta(minutes=1),
        content={"parts": [{"type": "text", "text": "我住在北京"}]},
    )
    correction = pending(
        conversation_kind=ConversationKind.DIRECT,
        content={
            "parts": [
                {
                    "type": "quote",
                    "quoted_message_id": old_source.message_id,
                    "quoted_sender_id": "u1",
                    "quoted_text": "我住在北京",
                },
                {"type": "text", "text": "我更正一下，我现在住上海"},
            ]
        },
    )
    source = FakeSource(rows=[correction])
    producer = FakeProduce(result=sendable())
    corrector = FakeMemoryCorrector()
    history = FakeHistory(rows=[old_source])

    tick = await worker(
        source,
        producer,
        config=replace(CONFIG, memory_corrections_enabled=True),
        history=history,
        memory_corrector=corrector,
    ).run_once()

    assert tick.error is None
    assert corrector.calls[0]["source_message_id"] == old_source.message_id
    assert corrector.calls[0]["correction_message_id"] == correction.message_id
    assert "我住在北京" not in producer.commands[0].recent_messages


async def test_memory_sources_changing_during_prompt_build_fail_closed() -> None:
    corrector = FakeMemoryCorrector(source_snapshots=[("source-old",), ("source-new",)])
    producer = FakeProduce(result=sendable())

    tick = await worker(
        FakeSource(rows=[pending(conversation_kind=ConversationKind.DIRECT)]),
        producer,
        config=replace(CONFIG, memory_corrections_enabled=True),
        memory_corrector=corrector,
    ).run_once()

    assert tick.error == "memory_sources_changed"
    assert producer.commands == []


async def test_missing_memory_source_snapshot_fails_closed_before_generation() -> None:
    producer = FakeProduce(result=sendable())
    corrector = FakeMemoryCorrector(source_snapshot_error=RuntimeError("snapshot unavailable"))

    tick = await worker(
        FakeSource(rows=[pending(conversation_kind=ConversationKind.DIRECT)]),
        producer,
        config=replace(CONFIG, memory_corrections_enabled=True),
        memory_corrector=corrector,
    ).run_once()

    assert tick.error == "memory_source_snapshot_failed"
    assert producer.commands == []


async def test_fenced_response_carries_the_memory_source_snapshot() -> None:
    corrector = FakeMemoryCorrector(source_snapshots=[("fact-source",), ("fact-source",)])
    producer = FakeProduce(result=sendable())
    commitments = FakeCommitmentGate(
        description="已确认的承诺",
        source_refs=("commitment:commitment-a", "msg:commitment-source"),
    )

    tick = await worker(
        FakeSource(rows=[pending(conversation_kind=ConversationKind.DIRECT)]),
        producer,
        config=replace(CONFIG, memory_corrections_enabled=True),
        memory_corrector=corrector,
        commitments=commitments,
    ).run_once()

    assert tick.error is None
    assert producer.commands[0].memory_source_fence_required
    assert set(producer.commands[0].memory_source_refs) == {
        "msg:fact-source",
        "commitment:commitment-a",
        "msg:commitment-source",
        "msg:conv-1:1",
    }


async def test_memory_correction_is_disabled_by_default() -> None:
    old_source = HistoryMessage(
        message_id="conv-1:old",
        sender_channel_user_id="u1",
        occurred_at=NOW - timedelta(minutes=1),
        content={"parts": [{"type": "text", "text": "我住在北京"}]},
    )
    correction = pending(
        conversation_kind=ConversationKind.DIRECT,
        content={
            "parts": [
                {
                    "type": "quote",
                    "quoted_message_id": old_source.message_id,
                    "quoted_sender_id": "u1",
                    "quoted_text": "我住在北京",
                },
                {"type": "text", "text": "我更正一下，我现在住上海"},
            ]
        },
    )
    producer = FakeProduce(result=sendable())
    corrector = FakeMemoryCorrector()

    await worker(
        FakeSource(rows=[correction]),
        producer,
        history=FakeHistory(rows=[old_source]),
        memory_corrector=corrector,
    ).run_once()

    assert corrector.calls == []
    assert "我住在北京" in producer.commands[0].recent_messages


async def test_unique_self_quote_without_message_id_can_identify_correction_source() -> None:
    old_source = HistoryMessage(
        message_id="conv-1:old",
        sender_channel_user_id="u1",
        occurred_at=NOW - timedelta(minutes=1),
        content={"parts": [{"type": "text", "text": "我住在北京"}]},
    )
    correction = pending(
        conversation_kind=ConversationKind.DIRECT,
        content={
            "parts": [
                {"type": "quote", "quoted_sender_id": "u1", "quoted_text": "我住在北京"},
                {"type": "text", "text": "我更正一下，我现在住上海"},
            ]
        },
    )
    corrector = FakeMemoryCorrector()

    await worker(
        FakeSource(rows=[correction]),
        FakeProduce(result=sendable()),
        config=replace(CONFIG, memory_corrections_enabled=True),
        history=FakeHistory(rows=[old_source]),
        memory_corrector=corrector,
    ).run_once()

    assert corrector.calls[0]["source_message_id"] == old_source.message_id


async def test_ambiguous_text_quote_and_failed_fence_fail_closed() -> None:
    old_source = HistoryMessage(
        message_id="conv-1:old",
        sender_channel_user_id="u1",
        occurred_at=NOW - timedelta(minutes=1),
        content={"parts": [{"type": "text", "text": "我住在北京"}]},
    )
    duplicate_source = replace(old_source, message_id="conv-1:older")
    correction = pending(
        conversation_kind=ConversationKind.DIRECT,
        content={
            "parts": [
                {"type": "quote", "quoted_sender_id": "u1", "quoted_text": "我住在北京"},
                {"type": "text", "text": "我更正一下，我现在住上海"},
            ]
        },
    )
    ambiguous = FakeMemoryCorrector()
    await worker(
        FakeSource(rows=[correction]),
        FakeProduce(result=sendable()),
        config=replace(CONFIG, memory_corrections_enabled=True),
        history=FakeHistory(rows=[old_source, duplicate_source]),
        memory_corrector=ambiguous,
    ).run_once()
    assert ambiguous.calls == []

    broken = FakeMemoryCorrector(error=RuntimeError("fence unavailable"))
    producer = FakeProduce(result=sendable())
    tick = await worker(
        FakeSource(rows=[correction]),
        producer,
        config=replace(CONFIG, memory_corrections_enabled=True),
        history=FakeHistory(rows=[old_source]),
        memory_corrector=broken,
    ).run_once()
    assert tick.error == "memory_correction_failed"
    assert producer.commands == []


async def test_ambiguous_or_foreign_quote_cannot_invalidate_memory_source() -> None:
    old_source = HistoryMessage(
        message_id="conv-1:old",
        sender_channel_user_id="u2",
        occurred_at=NOW - timedelta(minutes=1),
        content={"parts": [{"type": "text", "text": "我住在北京"}]},
    )
    correction = pending(
        conversation_kind=ConversationKind.DIRECT,
        content={
            "parts": [
                {
                    "type": "quote",
                    "quoted_message_id": old_source.message_id,
                    "quoted_sender_id": "u2",
                    "quoted_text": "我住在北京",
                },
                {"type": "text", "text": "我更正一下，我现在住上海"},
            ]
        },
    )
    corrector = FakeMemoryCorrector()

    await worker(
        FakeSource(rows=[correction]),
        FakeProduce(result=sendable()),
        config=replace(CONFIG, memory_corrections_enabled=True),
        history=FakeHistory(rows=[old_source]),
        memory_corrector=corrector,
    ).run_once()

    assert corrector.calls == []


def worker_with_sleep(
    source: FakeSource,
    produce: FakeProduce,
    slept: list[float],
    config: AutoReplyConfig = CONFIG,
    history: FakeHistory | None = None,
) -> AutoReplyWorker:
    """注入假 sleep，用于断言拟人延迟而不真的等待。"""

    async def _fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    return AutoReplyWorker(
        source=source,
        history=history or FakeHistory(),
        produce=cast(ProduceResponseHandler, produce),
        clock=FixedClock(),
        config=config,
        sleep=_fake_sleep,
    )


# ------------------------------------------------------------ 发送配额（W2）


@dataclass
class FakeSendLedger:
    records: list[Any] = field(default_factory=list)
    #: 跨会话的主动总量。默认 0 表示"今天还没主动说过话"。
    proactive_total: int = 0
    #: 她在这个会话里最近一次说出话的时刻（轮次水位）。``None`` = 还没说过。
    spoken_at: datetime | None = None

    async def recent_sends(self, *, conversation_id: str, since: datetime) -> Sequence[Any]:
        return [r for r in self.records if r.sent_at >= since]

    async def count_proactive(self, *, since: datetime) -> int:
        return self.proactive_total

    async def last_agent_speech_at(self, *, conversation_id: str) -> datetime | None:
        return self.spoken_at


def sent_record(minutes_ago: int, kind: SendKind = SendKind.PASSIVE) -> SendRecord:
    return SendRecord(
        conversation_id="conv-1", sent_at=NOW - timedelta(minutes=minutes_ago), kind=kind
    )


async def test_quota_is_computed_and_attached_to_command() -> None:
    """配额结论要随命令进管道——它决定这次会不会被拦。"""
    ledger = FakeSendLedger()
    worker_with_ledger = AutoReplyWorker(
        source=FakeSource(rows=[pending()]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, FakeProduce(result=silent())),
        clock=FixedClock(),
        config=CONFIG,
        send_ledger=ledger,
    )

    await worker_with_ledger.run_once()

    command = worker_with_ledger._produce.commands[0]  # type: ignore[attr-defined]
    assert command.quota is not None
    assert command.quota.allowed is True


async def test_quota_blocks_after_hourly_limit_is_reached() -> None:
    """连发三条之后，第四条在决策层就被拦，不进模型。

    这是 W2 的核心承诺：配额在平台侧拦，``reason_code`` 可查，
    而不是靠通道发不出去。

    用"被 @ 的消息"来测，因为它走 passive 账本——群里的闲聊走 proactive，
    一天只允许一条，测不出"一小时三条"这条线。上限在这里显式配成 3，
    免得测试跟着默认值走：默认值会随真实使用调整，而这条用例测的是
    "刚好到上限"这个边界本身。
    """
    config = replace(CONFIG, quota=SendQuotaConfig(group_hourly=3, group_daily=100))
    ledger = FakeSendLedger(records=[sent_record(50), sent_record(30), sent_record(10)])
    producer = FakeProduce(result=silent())
    worker_with_quota = AutoReplyWorker(
        source=FakeSource(
            rows=[
                pending(
                    content={
                        "parts": [{"type": "text", "text": "你看下这个"}],
                        "mentions": [{"kind": "user", "channel_user_id": AGENT}],
                    }
                )
            ]
        ),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=config,
        send_ledger=ledger,
    )

    await worker_with_quota.run_once()

    command = producer.commands[0]
    assert command.quota is not None
    assert command.quota.allowed is False
    assert command.quota.reason is QuotaReason.HOURLY_LIMIT


async def test_private_chat_is_not_judged_by_group_limits() -> None:
    """回归：私聊里一小时第 4 句必须放行。

    真实事故：回了 3 句之后第 4 句被判 ``quota_exceeded``，用户视角是
    "我问了好几句，它只回一次"。根因是配额只有一个上限，把群聊的刷屏界
    套到了私聊上。这里用"同一份流水、只改会话类型"来钉住这个区分。
    """
    records = [sent_record(m) for m in (50, 40, 30, 20, 10, 5)]
    config = replace(CONFIG, quota=SendQuotaConfig(group_hourly=3, group_daily=100))

    async def quota_for(kind: ConversationKind) -> bool:
        producer = FakeProduce(result=silent())
        worker = AutoReplyWorker(
            source=FakeSource(
                rows=[
                    pending(
                        conversation_kind=kind,
                        # 带 @ 是为了让群聊也走 passive 账本：不带的群消息走
                        # proactive（一天一条），测不到这里要测的那条线。
                        content={
                            "parts": [{"type": "text", "text": "你看下这个"}],
                            "mentions": [{"kind": "user", "channel_user_id": AGENT}],
                        },
                    )
                ]
            ),
            history=FakeHistory(),
            produce=cast(ProduceResponseHandler, producer),
            clock=FixedClock(),
            config=config,
            send_ledger=FakeSendLedger(records=records),
        )
        await worker.run_once()
        decision = producer.commands[0].quota
        assert decision is not None
        return decision.allowed is True

    assert await quota_for(ConversationKind.DIRECT) is True
    assert await quota_for(ConversationKind.GROUP) is False


async def test_ledger_failure_falls_open_not_closed() -> None:
    """读不到流水就当成没配配额。

    配额是"防止说太多"的护栏，不是"防止漏回"的关卡。读失败就拦下
    等于把一次数据库抖动变成"它不回我"。
    """

    class BrokenLedger:
        async def recent_sends(self, *, conversation_id: str, since: datetime) -> Sequence[Any]:
            raise RuntimeError("db down")

        async def count_proactive(self, *, since: datetime) -> int:
            raise RuntimeError("db down")

        async def last_agent_speech_at(self, *, conversation_id: str) -> datetime | None:
            raise RuntimeError("db down")

    producer = FakeProduce(result=silent())
    worker_with_broken = AutoReplyWorker(
        source=FakeSource(rows=[pending()]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=CONFIG,
        send_ledger=BrokenLedger(),
    )

    await worker_with_broken.run_once()

    assert producer.commands[0].quota is None


async def test_directed_message_is_billed_as_passive() -> None:
    """被 @ 的额度是 passive，不该消耗"今天主动说过一次"的那份额度。"""
    ledger = FakeSendLedger(records=[sent_record(10, kind=SendKind.PROACTIVE)])
    producer = FakeProduce(result=silent())
    worker_with_quota = AutoReplyWorker(
        source=FakeSource(
            rows=[
                pending(
                    content={
                        "parts": [{"type": "text", "text": "你看下"}],
                        "mentions": [{"kind": "user", "channel_user_id": AGENT}],
                    }
                )
            ]
        ),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=CONFIG,
        send_ledger=ledger,
    )

    await worker_with_quota.run_once()

    assert producer.commands[0].quota.allowed is True


async def test_same_speaker_continuation_is_not_blocked_by_proactive_quota() -> None:
    config = replace(
        OPEN_CONFIG,
        quota=SendQuotaConfig(proactive_daily=1, group_hourly=5, group_daily=10),
        interest_shadow=True,
    )
    history = FakeHistory(
        replies=[
            ReplyTurn(
                message_id="before-reply",
                sender_channel_user_id="u1",
                occurred_at=NOW - timedelta(seconds=20),
            )
        ],
        rows=[
            HistoryMessage(
                message_id="before-reply",
                sender_channel_user_id="u1",
                occurred_at=NOW - timedelta(seconds=30),
                content={"parts": [{"type": "text", "text": "接着聊"}]},
            ),
            HistoryMessage(
                message_id="agent-reply",
                sender_channel_user_id=AGENT,
                occurred_at=NOW - timedelta(seconds=20),
                content={"parts": [{"type": "text", "text": "上一句回复"}]},
            ),
        ],
    )
    ledger = FakeSendLedger(
        records=[sent_record(10, kind=SendKind.PROACTIVE)],
        proactive_total=1,
    )
    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pending()]),
        history=history,
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=config,
        preferences=cast(Any, FakePreferenceService(hit=_hotpot_hit(0.71))),
        send_ledger=ledger,
    )

    await subject.run_once()

    command = producer.commands[0]
    assert command.turn is not None
    assert command.turn.partner_id == "u1"
    assert command.quota is not None and command.quota.allowed
    assert command.max_chars == config.group_max_chars
    assert command.signal.interest_score == 0.71
    assert command.shadow is False


# ------------------------------------------------- 轮次水位（L1，2026-11-23）


async def test_message_arriving_while_she_was_typing_is_not_answered_again() -> None:
    """轮次水位：她上一次开口**之前**到达的群消息，不再单独开一轮。

    真实事故（2026-11-23 21:49）：对方 21:49:13 发了第二张图，她 21:49:20
    才说完上一句。系统按"这条消息还没有 ``chat_actions``"又给它开了一轮，
    于是同一个话题她连回两条。逐条看那两条都"有理由"，所以按消息类型
    打补丁永远修不干净——问题是"一条刺激被算了两次"。
    """
    ledger = FakeSendLedger(spoken_at=NOW)
    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pending(occurred_at=NOW - timedelta(seconds=5))]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=CONFIG,
        send_ledger=ledger,
    )

    tick = await subject.run_once()

    assert producer.commands == []
    assert producer.abandoned == [TURN_COVERED_REASON]
    assert tick.reason_code == TURN_COVERED_REASON


async def test_mention_candidates_include_people_who_spoke_long_ago() -> None:
    """「把 X 叫出来」问的是"你认不认识他"，不是"他刚才说话了吗"。

    2026-11-24 实测：用户让她 @ 李孬蛋，她答「@不了，他不在我能叫到的名单里」——
    李孬蛋在那个群有 400+ 条历史消息，只是当天没说话。候选只取最近十几条历史
    的发言人就必然漏掉他。
    """
    history = FakeHistory(
        rows=[
            HistoryMessage(
                message_id="conv-1:0",
                sender_channel_user_id="u1",
                occurred_at=NOW - timedelta(minutes=1),
                content={"parts": [{"type": "text", "text": "把他叫出来"}]},
            )
        ],
        speakers=["u1", "u9"],
    )
    names = FakeDisplayNames(names_by_id={"u1": "羊驼大王", "u9": "李孬蛋"})
    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pending()]),
        history=history,
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=replace(CONFIG, mention_enabled=True),
        display_names=cast(Any, names),
    )

    await subject.run_once()

    candidates = producer.commands[0].mention_candidates
    assert ("李孬蛋", "u9") in candidates
    assert ("羊驼大王", "u1") in candidates


async def test_mention_candidates_exclude_herself_and_are_off_by_default() -> None:
    """候选里不能有她自己（@ 自己是最强的机器指纹），开关默认关。"""
    history = FakeHistory(speakers=[AGENT, "u1"])
    names = FakeDisplayNames(names_by_id={AGENT: "我真的不是肥鱼", "u1": "羊驼大王"})

    for enabled, expected in ((False, 0), (True, 1)):
        producer = FakeProduce(result=sendable())
        subject = AutoReplyWorker(
            source=FakeSource(rows=[pending()]),
            history=history,
            produce=cast(ProduceResponseHandler, producer),
            clock=FixedClock(),
            config=replace(CONFIG, mention_enabled=enabled),
            display_names=cast(Any, names),
        )

        await subject.run_once()

        candidates = producer.commands[0].mention_candidates
        assert len(candidates) == expected
        assert all(name != "我真的不是肥鱼" for name, _ in candidates)


async def test_mention_candidate_lookup_failure_still_replies() -> None:
    """候选查询炸了只是"少几个可 @ 的人"，绝不能连回复一起丢掉。"""
    history = FakeHistory(speakers=["u9"], speaker_error=RuntimeError("db down"))
    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pending()]),
        history=history,
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=replace(CONFIG, mention_enabled=True),
        display_names=cast(Any, FakeDisplayNames(names_by_id={"u9": "李孬蛋"})),
    )

    await subject.run_once()

    assert len(producer.commands) == 1
    assert producer.commands[0].mention_candidates == ()


async def test_directed_message_keeps_pending_even_on_non_retryable_error() -> None:
    """被 @ 的消息即使遇到"不可重试"错误，也要留一次机会。

    2026-11-24 实测：两条明确 @ 她的消息（「@我真的不是肥鱼」）因为上游返回
    坏 body 被判不可重试，直接 `abandon` → 永远不会回。宁可多试两次
    （``max_attempts`` 兜底），也不能"被点名却不回"。
    """
    producer = FakeProduce(result=Err(InvalidValueError("模型输出不合协议")))
    subject = AutoReplyWorker(
        source=FakeSource(
            rows=[
                pending(
                    content={
                        "parts": [{"type": "text", "text": "@她 你在吗"}],
                        "mentions": [{"kind": "user", "channel_user_id": AGENT}],
                    }
                )
            ]
        ),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=CONFIG,
    )

    tick = await subject.run_once()

    assert producer.abandoned == [], "定向消息不能一失败就收尾"
    assert tick.error == "invalid_value"


async def test_group_chatter_is_not_processed_while_the_model_is_failing() -> None:
    """模型连续失败后开一分钟冷却：非定向消息直接收尾，别排队等一个必然失败。

    2026-11-24 实测：抖动 20 分钟里决策延迟峰值 24 分钟，17:00 一次排空 250 条。
    """
    failing = FakeProduce(result=Err(LlmUnavailableError("上游挂了", retryable=True)))
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pending()]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, failing),
        clock=FixedClock(),
        config=CONFIG,
    )

    for _ in range(3):
        await subject.run_once()

    producer = FakeProduce(result=sendable())
    subject._produce = cast(ProduceResponseHandler, producer)
    tick = await subject.run_once()

    assert producer.commands == []
    assert tick.reason_code == "llm_unavailable_cooldown"
    assert producer.abandoned == ["llm_unavailable_cooldown"]


async def test_directed_message_still_goes_through_during_cooldown() -> None:
    """冷却只拦"没人点她"的消息：@ 她、私聊照旧处理，宁可慢不能漏。"""
    failing = FakeProduce(result=Err(LlmUnavailableError("上游挂了", retryable=True)))
    directed = pending(
        content={
            "parts": [{"type": "text", "text": "@她 你在吗"}],
            "mentions": [{"kind": "user", "channel_user_id": AGENT}],
        }
    )
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pending()]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, failing),
        clock=FixedClock(),
        config=CONFIG,
    )
    for _ in range(3):
        await subject.run_once()
    subject._source = FakeSource(rows=[directed])

    producer = FakeProduce(result=sendable())
    subject._produce = cast(ProduceResponseHandler, producer)
    await subject.run_once()

    assert len(producer.commands) == 1


async def test_old_pending_messages_are_not_folded_into_the_turn() -> None:
    """水位只回看两分钟：更早的积压消息照常处理。

    没有这个上界，一次通道积压之后她回一条，就会把几十分钟里所有群消息一次性
    判成"已被回答"。那些问题里有可能没 @ 但确实在问她的，用户看到的是
    "我发了一堆它一句都没回"，而日志里全是 ``covered_by_turn``。
    """
    ledger = FakeSendLedger(spoken_at=NOW)
    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pending(occurred_at=NOW - timedelta(minutes=10))]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=CONFIG,
        send_ledger=ledger,
    )

    await subject.run_once()

    assert len(producer.commands) == 1
    assert producer.abandoned == []


async def test_directed_message_is_never_covered_by_the_previous_turn() -> None:
    """@ 她的消息不受水位限制：被点名必须回。

    这一条是水位机制的边界——没有它，"她刚说完话"就会变成"她现在听不见
    有人叫她"，而用户完全看不出区别。
    """
    ledger = FakeSendLedger(spoken_at=NOW)
    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(
            rows=[
                pending(
                    occurred_at=NOW - timedelta(seconds=5),
                    content={
                        "parts": [{"type": "text", "text": "你在吗"}],
                        "mentions": [{"kind": "user", "channel_user_id": AGENT}],
                    },
                )
            ]
        ),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=CONFIG,
        send_ledger=ledger,
    )

    await subject.run_once()

    assert len(producer.commands) == 1
    assert producer.abandoned == []


async def test_private_chat_ignores_the_turn_watermark() -> None:
    """私聊里每条消息都是对她说的，"她刚说完就当没看见"是另一个方向的 bug。

    用户视角是"我问了好几句它只回一次"，比多回一条糟糕得多。
    """
    ledger = FakeSendLedger(spoken_at=NOW)
    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(
            rows=[
                pending(
                    conversation_kind=ConversationKind.DIRECT,
                    occurred_at=NOW - timedelta(seconds=5),
                )
            ]
        ),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=CONFIG,
        send_ledger=ledger,
    )

    await subject.run_once()

    assert len(producer.commands) == 1
    assert producer.abandoned == []


async def test_watermark_query_failure_still_answers() -> None:
    """读不到水位就当没有水位：漏回一句比"把没回答的消息当成回答过了"糟。"""

    class BrokenLedger:
        async def recent_sends(self, *, conversation_id: str, since: datetime) -> Sequence[Any]:
            return []

        async def count_proactive(self, *, since: datetime) -> int:
            return 0

        async def last_agent_speech_at(self, *, conversation_id: str) -> datetime | None:
            raise RuntimeError("db down")

    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pending(occurred_at=NOW - timedelta(seconds=5))]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=CONFIG,
        send_ledger=BrokenLedger(),
    )

    await subject.run_once()

    assert len(producer.commands) == 1


async def test_continuation_is_capped_by_the_ambient_burst_window() -> None:
    """续话记自发账，不吃"一天主动开口一次"的额度，但受一分钟一条的约束。

    记被动等于"只要有人说话我就能说"（2026-11-23 那个群两分钟六条就是这么漏的），
    记主动又会让 ``proactive_daily=1`` 把"对方接着说、她接着聊"整个掐死。
    """
    config = replace(
        OPEN_CONFIG,
        quota=SendQuotaConfig(proactive_daily=1, group_hourly=50, group_daily=100),
        interest_shadow=True,
    )
    history = FakeHistory(
        replies=[
            ReplyTurn(
                message_id="before-reply",
                sender_channel_user_id="u1",
                occurred_at=NOW - timedelta(seconds=20),
            )
        ],
        rows=[
            HistoryMessage(
                message_id="before-reply",
                sender_channel_user_id="u1",
                occurred_at=NOW - timedelta(seconds=30),
                content={"parts": [{"type": "text", "text": "接着聊"}]},
            ),
            HistoryMessage(
                message_id="agent-reply",
                sender_channel_user_id=AGENT,
                occurred_at=NOW - timedelta(seconds=20),
                content={"parts": [{"type": "text", "text": "上一句回复"}]},
            ),
        ],
    )
    ledger = FakeSendLedger(
        records=[
            SendRecord(
                conversation_id="conv-1",
                sent_at=NOW - timedelta(seconds=10),
                kind=SendKind.AMBIENT,
            )
        ]
    )
    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pending()]),
        history=history,
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=config,
        preferences=cast(Any, FakePreferenceService(hit=_hotpot_hit(0.71))),
        send_ledger=ledger,
    )

    await subject.run_once()

    quota = producer.commands[0].quota
    assert quota is not None
    assert quota.allowed is False
    assert quota.reason is QuotaReason.AMBIENT_BURST_LIMIT


# ------------------------------------------------------- 她自己的口味（P 系列）


@dataclass
class FakePreferenceService:
    """只做三件事：给出命中、判断值不值得开口、记下被问过什么。"""

    config: PreferenceConfig = field(default_factory=PreferenceConfig)
    hit: PreferenceHit | None = None
    chimed: bool = True
    texts: list[str | None] = field(default_factory=list)
    batch_texts: list[tuple[str | None, ...]] = field(default_factory=list)

    async def load(
        self,
        *,
        agent_id: str,
        text: str | None,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> PreferenceSnapshot:
        self.texts.append(text)
        return PreferenceSnapshot(seeds=HOTPOT, hit=self.hit)

    async def load_batch(
        self,
        *,
        agent_id: str,
        texts: Sequence[str | None],
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> PreferenceSnapshot:
        batch = tuple(texts)
        self.batch_texts.append(batch)
        self.texts.extend(batch)
        return PreferenceSnapshot(seeds=HOTPOT, hit=self.hit)

    def should_chime_in(self, hit: PreferenceHit | None) -> bool:
        return self.chimed and hit is not None


HOTPOT = (
    Preference(
        pref_id="hotpot",
        kind=PreferenceKind.LIKE,
        strength=0.9,
        topics=("火锅",),
        statement="你爱吃火锅",
        behaviour="眼睛一亮，主动追问吃什么锅底",
        boundary="别把话题硬拽回火锅，聊完就过去",
        state=PreferenceState.LIKE,
    ),
)


def _hotpot_hit(score: float = 0.71) -> PreferenceHit:
    return PreferenceHit(
        pref_id="hotpot",
        kind=PreferenceKind.LIKE,
        score=score,
        strength=0.9,
    )


def alive_history(minutes: int = 5, sender: str = "u2") -> FakeHistory:
    """让群"还热着"：一条 ``minutes`` 分钟前别人发的消息。

    群聊主动插话要求"最近 30 分钟内至少 2 条别人的消息（含当前这条）"，
    所以历史里必须有至少一条，否则会被 ``group_not_alive`` 拦掉。
    """
    return FakeHistory(
        rows=[
            HistoryMessage(
                message_id="conv-1:0",
                sender_channel_user_id=sender,
                occurred_at=NOW - timedelta(minutes=minutes),
                content={"parts": [{"type": "text", "text": "刚吃完"}]},
            )
        ]
    )


def worker_with_preferences(
    *,
    service: FakePreferenceService | None,
    config: AutoReplyConfig = CONFIG,
    rows: list[PendingMessage] | None = None,
    history: FakeHistory | None = None,
) -> tuple[AutoReplyWorker, FakeProduce]:
    producer = FakeProduce(result=silent())
    return (
        AutoReplyWorker(
            source=FakeSource(rows=rows or [pending()]),
            history=history if history is not None else alive_history(),
            produce=cast(ProduceResponseHandler, producer),
            clock=FixedClock(),
            config=config,
            preferences=cast(Any, service),
        ),
        producer,
    )


OPEN_CONFIG = AutoReplyConfig(
    agent_channel_user_id=AGENT,
    think_delay_seconds=(0.0, 0.0),
    merge_quiet_seconds=0.0,
    interest_open=True,
)


async def test_preference_hit_drives_interest_score() -> None:
    """主动接话的分现在来自**她自己的口味**，不是发言人的画像。

    旧实现打的是「这条消息与发言人兴趣的相似度」，从设计上就不成立：
    群里 A 聊他自己喜欢的摄影，她凭什么插话。
    """
    service = FakePreferenceService(hit=_hotpot_hit(0.71))

    subject, producer = worker_with_preferences(service=service, config=OPEN_CONFIG)
    await subject.run_once()

    assert producer.commands[0].signal.interest_score == 0.71
    assert service.texts  # 确实拿消息正文去打了分


async def test_preference_skipped_when_directly_addressed() -> None:
    """被 @ 了就该回，没必要先证明"这事我关心"——省一次嵌入。"""
    service = FakePreferenceService(hit=_hotpot_hit(0.71))

    subject, producer = worker_with_preferences(
        service=service,
        config=OPEN_CONFIG,
        rows=[
            pending(
                content={
                    "parts": [{"type": "text", "text": "你看下"}],
                    "mentions": [{"kind": "user", "channel_user_id": AGENT}],
                }
            )
        ],
    )
    await subject.run_once()

    assert producer.commands[0].signal.interest_score == 0.0
    assert service.texts == []


async def test_interest_closed_means_zero_even_with_hit() -> None:
    """interest_open=False 时不主动开口——灰度开关不能靠"分数刚好不够高"来兜。"""
    service = FakePreferenceService(hit=_hotpot_hit(0.95))

    subject, producer = worker_with_preferences(service=service)
    await subject.run_once()

    assert producer.commands[0].signal.interest_score == 0.0


async def test_below_threshold_hit_does_not_count() -> None:
    service = FakePreferenceService(hit=_hotpot_hit(0.95), chimed=False)

    subject, producer = worker_with_preferences(service=service, config=OPEN_CONFIG)
    await subject.run_once()

    assert producer.commands[0].signal.interest_score == 0.0


async def test_no_preference_service_means_zero() -> None:
    """没装偏好服务（preference_enabled=False）时这条路径不存在，分数恒 0。"""
    subject, producer = worker_with_preferences(service=None, config=OPEN_CONFIG)

    await subject.run_once()

    assert producer.commands[0].signal.interest_score == 0.0


async def test_hit_renders_into_dynamic_block_but_not_stable() -> None:
    """命中信息进动态段，**不进稳定前缀**——种子里才允许有常量。

    长出来的偏好与命中每轮都可能变，放进前缀等于每轮破一次缓存
    （命中价是未命中的 1/50）。
    """
    service = FakePreferenceService(hit=_hotpot_hit(0.71))
    subject, producer = worker_with_preferences(service=service, config=OPEN_CONFIG)

    await subject.run_once()

    assert producer.commands[0].preference != ""
    assert producer.commands[0].preference not in CONFIG.preferences


# ------------------------------------------------- 主动接话头（P5）


FOLLOW_UP_CONFIG = replace(
    CONFIG,
    follow_up_enabled=True,
    follow_up_lookback=timedelta(days=3),
    follow_up_limit=10,
)


@dataclass
class FakeThreadSource:
    rows: list[PendingMessage] = field(default_factory=list)
    open_calls: int = 0

    async def find_pending(
        self, *, since: datetime, exclude_sender: str | None, limit: int
    ) -> Sequence[PendingMessage]:
        return []

    async def find_open_threads(self, *, since: datetime, limit: int) -> Sequence[PendingMessage]:
        self.open_calls += 1
        return self.rows[:limit]


def old_message(text: str, *, sender: str = "u1", minutes: int = 60) -> PendingMessage:
    return PendingMessage(
        message_id="conv-1:9",
        conversation_id="conv-1",
        tenant_id="t1",
        workspace_id=None,
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        conversation_kind=ConversationKind.DIRECT,
        sender_channel_user_id=sender,
        occurred_at=NOW - timedelta(minutes=minutes),
        content={"parts": [{"type": "text", "text": text}]},
    )


def worker_with_threads(
    *, rows: list[PendingMessage], config: AutoReplyConfig = FOLLOW_UP_CONFIG
) -> tuple[AutoReplyWorker, FakeProduce, FakeThreadSource]:
    producer = FakeProduce(result=silent())
    source = FakeThreadSource(rows=rows)
    worker = AutoReplyWorker(
        source=cast(Any, source),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=config,
    )
    return worker, producer, source


async def test_follow_up_disabled_never_queries() -> None:
    """默认关闭时必须**连库都不查**——一个"关掉了但还在扫"的开关不是开关。"""
    worker, producer, source = worker_with_threads(
        rows=[old_message("你在干嘛呀")],
        config=replace(CONFIG, follow_up_enabled=False),
    )

    await worker.run_once()

    assert source.open_calls == 0
    assert producer.commands == []


async def test_hung_question_triggers_proactive_turn() -> None:
    worker, producer, _ = worker_with_threads(rows=[old_message("你在干嘛呀")])

    await worker.run_once()

    assert producer.commands
    command = producer.commands[0]
    assert command.signal.proactive is True
    assert command.follow_up
    assert "你在干嘛呀" in command.follow_up


async def test_plain_statement_does_not_trigger() -> None:
    worker, producer, _ = worker_with_threads(rows=[old_message("今天天气不错")])

    await worker.run_once()

    assert producer.commands == []


async def test_agent_own_closing_triggers_open_loop() -> None:
    """她上次说「回头聊」然后再没下文——这条只可能来自她自己的消息。"""
    worker, producer, _ = worker_with_threads(
        rows=[old_message("我先去忙了，下次聊", sender=AGENT, minutes=60 * 24 * 3)]
    )

    await worker.run_once()

    assert producer.commands
    assert "下次聊" in producer.commands[0].follow_up


async def test_recent_message_is_too_soon_for_follow_up() -> None:
    """刚安静几分钟就自己接一句，是最像机器的行为。"""
    worker, producer, _ = worker_with_threads(rows=[old_message("你在干嘛呀", minutes=1)])

    await worker.run_once()

    assert producer.commands == []


# --------------------------------------------- 主动插话的四道闸门（B/C/D/E）


async def test_mentions_other_blocks_chiming_in() -> None:
    """那条消息 @ 了别人 → 她不该插嘴。

    典型场景：A 发「@张三 晚上吃火锅去不」。火锅命中分很高，但张三还没回话，
    她先插一句「我也想去」就是**插进别人正在进行的一对一对话**——
    这比接错话题更招人烦。
    """
    service = FakePreferenceService(hit=_hotpot_hit(0.71))

    subject, producer = worker_with_preferences(
        service=service,
        config=OPEN_CONFIG,
        rows=[
            pending(
                content={
                    "parts": [{"type": "text", "text": "@张三 晚上吃火锅去不"}],
                    "mentions": [{"kind": "user", "channel_user_id": "u2"}],
                }
            )
        ],
    )
    await subject.run_once()

    assert producer.commands[0].signal.interest_score == 0.0


async def test_dead_group_blocks_chiming_in() -> None:
    """群里 6 小时没人说话，她不该突然接一句旧话题。

    这证明她一直在盯着屏幕等人提到火锅——比"答得不自然"更像机器。
    """
    service = FakePreferenceService(hit=_hotpot_hit(0.71))

    subject, producer = worker_with_preferences(
        service=service,
        config=OPEN_CONFIG,
        history=alive_history(minutes=360),
    )
    await subject.run_once()

    assert producer.commands[0].signal.interest_score == 0.0


async def test_direct_conversation_skips_alive_check() -> None:
    """私聊没有"群里热不热"这回事，不该被它拦住。"""
    service = FakePreferenceService(hit=_hotpot_hit(0.71))

    subject, producer = worker_with_preferences(
        service=service,
        config=OPEN_CONFIG,
        rows=[pending(conversation_kind=ConversationKind.DIRECT)],
        history=FakeHistory(),
    )
    await subject.run_once()

    # 私聊本来就走 directed 分支，兴趣分不参与决策——这里验的是
    # 它不会因为"群不热"被额外打断，所以信号照常（0 分是私聊的正常值）。
    assert producer.commands[0].signal.is_direct_message is True


async def test_proactive_turn_uses_shorter_char_limit() -> None:
    """主动插话的字数上限必须比被动回复紧得多（默认 40 vs 200）。"""
    service = FakePreferenceService(hit=_hotpot_hit(0.71))

    subject, producer = worker_with_preferences(service=service, config=OPEN_CONFIG)
    await subject.run_once()

    assert producer.commands[0].max_chars == OPEN_CONFIG.proactive_max_chars
    assert producer.commands[0].max_chars < OPEN_CONFIG.group_max_chars


async def test_passive_reply_keeps_group_char_limit() -> None:
    """被 @ 时用群聊正常上限——那是"回答问题"，可以长。"""
    service = FakePreferenceService(hit=_hotpot_hit(0.71))

    subject, producer = worker_with_preferences(
        service=service,
        config=OPEN_CONFIG,
        rows=[
            pending(
                content={
                    "parts": [{"type": "text", "text": "你看下"}],
                    "mentions": [{"kind": "user", "channel_user_id": AGENT}],
                }
            )
        ],
    )
    await subject.run_once()

    assert producer.commands[0].max_chars == OPEN_CONFIG.group_max_chars


# ------------------------------------------------------- 影子模式


async def test_shadow_marks_proactive_turn_as_shadow() -> None:
    """``interest_shadow=True`` 时，她自己想开口的那一轮必须带 shadow 标记。

    落地效果是"判断照做、正文照生成、但不发送"——这样既能拿到她会说什么，
    又不会在群里说出任何一句没验证过的话。
    """
    service = FakePreferenceService(hit=_hotpot_hit(0.71))

    subject, producer = worker_with_preferences(
        service=service,
        config=replace(OPEN_CONFIG, interest_shadow=True),
    )
    await subject.run_once()

    assert producer.commands[0].shadow is True


async def test_shadow_off_means_real_send() -> None:
    service = FakePreferenceService(hit=_hotpot_hit(0.71))

    subject, producer = worker_with_preferences(
        service=service,
        config=replace(OPEN_CONFIG, interest_shadow=False),
    )
    await subject.run_once()

    assert producer.commands[0].shadow is False


async def test_passive_reply_is_never_shadowed() -> None:
    """被 @ 的回复本来就要发，影子模式不该把它也吞掉。

    这条很关键：影子只针对"她自己想开口"的那一档。如果把它做成全局不发，
    开了影子就等于她整个人失声。
    """
    service = FakePreferenceService(hit=_hotpot_hit(0.71))

    subject, producer = worker_with_preferences(
        service=service,
        config=replace(OPEN_CONFIG, interest_shadow=True),
        rows=[
            pending(
                content={
                    "parts": [{"type": "text", "text": "你看下"}],
                    "mentions": [{"kind": "user", "channel_user_id": AGENT}],
                }
            )
        ],
    )
    await subject.run_once()

    assert producer.commands[0].shadow is False


# -------------------------------------------------------------- 信号提取


def test_text_excludes_quote_and_system_parts() -> None:
    """被引用的话和"拍了拍你"不是本次提问，混进正文会让模型答错对象。"""
    command = to_produce_command(
        pending(
            content={
                "parts": [
                    {"type": "quote", "quoted_text": "上一句别人的话", "quoted_sender_id": "u2"},
                    {"type": "text", "text": "这句怎么理解"},
                    {"type": "system", "event": "message.patted", "text": "有人拍了拍你"},
                ]
            }
        ),
        config=CONFIG,
    )

    assert command.signal.text == "这句怎么理解"


async def test_pat_uses_forced_reply_and_nudge_audit_code() -> None:
    class FixedNudge:
        async def decide(
            self, *, agent_id: str, channel_user_id: str, conversation_id: str
        ) -> NudgeDecision:
            return NudgeDecision(verdict=NudgeVerdict.REPLY, text="哎，我在这儿呢")

    producer = FakeProduce(result=sendable())
    source = FakeSource(
        rows=[
            pending(
                content={
                    "parts": [
                        {
                            "type": "system",
                            "event": "message.patted",
                            "text": "有人拍了拍你",
                        }
                    ],
                    "mentions": [{"kind": "user", "channel_user_id": AGENT}],
                }
            )
        ]
    )
    subject = AutoReplyWorker(
        source=source,
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=CONFIG,
        nudge=cast(NudgeResponder, FixedNudge()),
    )

    await subject.run_once()

    assert len(producer.commands) == 1
    assert producer.commands[0].forced_reply == "哎，我在这儿呢"
    assert producer.commands[0].system_action_code == "nudge_reply"


async def test_pat_merges_into_nearby_text_when_contextual_nudge_enabled() -> None:
    class FixedNudge:
        async def decide(
            self, *, agent_id: str, channel_user_id: str, conversation_id: str
        ) -> NudgeDecision:
            return NudgeDecision(verdict=NudgeVerdict.REPLY, text="哎，我在这儿呢")

    class Expression:
        async def express(
            self, *, history: str, persona: str, seed: str = "", declined: bool = False
        ) -> NudgeExpression:
            assert "你看下这个报错" in history
            return NudgeExpression(text="我看到了，接着说", status="generated")

    pat = pending(
        message_id="conv-1:9",
        occurred_at=NOW - timedelta(seconds=8),
        content={
            "parts": [{"type": "system", "event": "message.patted", "text": "有人拍了拍你"}],
            "mentions": [{"kind": "user", "channel_user_id": AGENT}],
        },
    )
    nearby = pending(
        message_id="conv-1:10",
        occurred_at=NOW - timedelta(seconds=7),
        content={"parts": [{"type": "text", "text": "你看下这个报错"}]},
    )
    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pat, nearby]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=replace(CONFIG, contextual_nudge_enabled=True, merge_quiet_seconds=6.0),
        nudge=cast(NudgeResponder, FixedNudge()),
        nudge_expression=cast(Any, Expression()),
    )

    tick = await subject.run_once()

    assert tick.replied
    assert tick.reason_code == "nudge_reply"
    assert tick.covered == (pat.message_id, nearby.message_id)
    assert len(producer.commands) == 1
    assert producer.commands[0].forced_reply == "我看到了，接着说"
    assert producer.commands[0].merged_message_ids == (nearby.message_id,)


@pytest.mark.parametrize(
    ("target", "age", "reason"), [("u2", 1, "nudge_not_targeted"), (AGENT, 180, "nudge_expired")]
)
async def test_stale_or_third_party_pat_is_silent(target: str, age: int, reason: str) -> None:
    event = pending(
        occurred_at=NOW - timedelta(seconds=age),
        content={
            "parts": [
                {"type": "system", "event": "message.patted"},
                {"type": "text", "text": "有人拍了拍你"},
            ],
            "mentions": [{"kind": "user", "channel_user_id": target}],
        },
    )
    producer = FakeProduce(result=sendable())
    agent = worker(FakeSource(rows=[event]), producer)
    result = await agent.run_once()
    assert result.reason_code == reason
    assert result.covered == (event.message_id,)
    assert not producer.commands and producer.abandoned == [reason]


async def test_photo_before_a_pat_does_not_steal_the_pat_as_reply_target() -> None:
    wrote_image = pending(
        occurred_at=NOW - timedelta(seconds=20),
        content={
            "parts": [{"type": "image"}],
            "mentions": [{"kind": "user", "channel_user_id": AGENT}],
        },
    )
    pat = pending(
        message_id="conv-1:2",
        occurred_at=NOW - timedelta(seconds=19),
        content={
            "parts": [{"type": "system", "event": "message.patted"}],
            "mentions": [{"kind": "user", "channel_user_id": AGENT}],
        },
    )
    producer = FakeProduce(result=sendable())
    agent = AutoReplyWorker(
        source=FakeSource(rows=[wrote_image, pat]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=replace(CONFIG, merge_quiet_seconds=6.0),
    )
    result = await agent.run_once()
    assert result.covered == (wrote_image.message_id,)
    assert producer.commands[0].message.message_id == wrote_image.message_id
    assert not producer.commands[0].signal.nudged
    assert producer.abandoned == []


async def test_pat_does_not_merge_text_across_another_speaker() -> None:
    class FixedNudge:
        async def decide(
            self, *, agent_id: str, channel_user_id: str, conversation_id: str
        ) -> NudgeDecision:
            return NudgeDecision(verdict=NudgeVerdict.REPLY, text="哎，我在这儿呢")

    class Expression:
        async def express(
            self, *, history: str, persona: str, seed: str = "", declined: bool = False
        ) -> NudgeExpression:
            assert "你看下这个报错" not in history
            return NudgeExpression(text="嗯，我在听", status="generated")

    pat = pending(
        message_id="conv-1:9",
        occurred_at=NOW - timedelta(seconds=9),
        content={
            "parts": [{"type": "system", "event": "message.patted", "text": "有人拍了拍你"}],
            "mentions": [{"kind": "user", "channel_user_id": AGENT}],
        },
    )
    intervening = pending(
        message_id="conv-1:10",
        sender_channel_user_id="u2",
        occurred_at=NOW - timedelta(seconds=8),
        content={"parts": [{"type": "text", "text": "我先补充一句"}]},
    )
    unrelated = pending(
        message_id="conv-1:11",
        occurred_at=NOW - timedelta(seconds=7),
        content={"parts": [{"type": "text", "text": "你看下这个报错"}]},
    )
    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pat, intervening, unrelated]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=replace(CONFIG, contextual_nudge_enabled=True, merge_quiet_seconds=6.0),
        nudge=cast(NudgeResponder, FixedNudge()),
        nudge_expression=cast(Any, Expression()),
    )

    tick = await subject.run_once()

    assert tick.covered == (pat.message_id,)
    assert producer.commands[0].merged_message_ids == ()


_NUDGE_POSITIVE_CONTEXTS = (
    "你看下这个报错",
    "那你觉得呢",
    "我刚才想问一下服务器",
    "我今天有点烦",
    "晚点一起吃饭吗",
)
_NUDGE_BOUNDARIES = (
    "other_speaker",
    "other_conversation",
    "outside_quiet_window",
    "mentions_other",
    "quotes_other",
    "group_pause",
    "second_nudge",
)
_NUDGE_TURN_CASES = tuple(
    (f"same_speaker_{index}", "same_speaker", text)
    for index, text in enumerate(_NUDGE_POSITIVE_CONTEXTS)
) + tuple(
    (f"{boundary}_{index}", boundary, "你看下这个报错")
    for boundary in _NUDGE_BOUNDARIES
    for index in range(5)
)


@pytest.mark.parametrize(("case_id", "boundary", "text"), _NUDGE_TURN_CASES)
async def test_contextual_nudge_only_covers_its_eligible_contiguous_turn(
    case_id: str,
    boundary: str,
    text: str,
) -> None:
    class FixedNudge:
        async def decide(
            self, *, agent_id: str, channel_user_id: str, conversation_id: str
        ) -> NudgeDecision:
            return NudgeDecision(verdict=NudgeVerdict.REPLY, text="哎，我在这儿呢")

    class Expression:
        async def express(
            self, *, history: str, persona: str, seed: str = "", declined: bool = False
        ) -> NudgeExpression:
            return NudgeExpression(text="我听到了，接着说", status="generated")

    pat_at = NOW - timedelta(seconds=10)
    text_at = NOW - timedelta(seconds=9)
    sender = "u1"
    conversation_id = "conv-1"
    parts = [{"type": "text", "text": text}]
    mentions: list[dict[str, str]] = []
    if boundary == "other_speaker":
        sender = "u2"
    elif boundary == "other_conversation":
        conversation_id = "conv-2"
    elif boundary == "outside_quiet_window":
        pat_at = NOW - timedelta(seconds=100)
        text_at = NOW - timedelta(seconds=70)
    elif boundary == "mentions_other":
        mentions = [{"kind": "user", "channel_user_id": "u2"}]
    elif boundary == "quotes_other":
        parts = [
            {"type": "quote", "quoted_sender_id": "u2", "quoted_text": "先这样"},
            {"type": "text", "text": text},
        ]
    elif boundary == "group_pause":
        parts = [{"type": "text", "text": "你先潜水吧"}]
        mentions = [{"kind": "user", "channel_user_id": AGENT}]
    elif boundary == "second_nudge":
        parts = [{"type": "system", "event": "message.patted", "text": "有人拍了拍你"}]
        mentions = [{"kind": "user", "channel_user_id": AGENT}]

    pat = pending(
        message_id=f"pat-{case_id}",
        occurred_at=pat_at,
        content={
            "parts": [{"type": "system", "event": "message.patted", "text": "有人拍了拍你"}],
            "mentions": [{"kind": "user", "channel_user_id": AGENT}],
        },
    )
    adjacent = pending(
        message_id=f"text-{case_id}",
        conversation_id=conversation_id,
        sender_channel_user_id=sender,
        occurred_at=text_at,
        content={"parts": parts, "mentions": mentions},
    )
    producer = FakeProduce(result=sendable())
    subject = AutoReplyWorker(
        source=FakeSource(rows=[pat, adjacent]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=replace(CONFIG, contextual_nudge_enabled=True, merge_quiet_seconds=6.0),
        nudge=cast(NudgeResponder, FixedNudge()),
        nudge_expression=cast(Any, Expression()),
    )

    tick = await subject.run_once()

    should_merge = boundary == "same_speaker"
    assert tick.covered == (
        (pat.message_id, adjacent.message_id) if should_merge else (pat.message_id,)
    )
    assert producer.commands[0].merged_message_ids == (
        (adjacent.message_id,) if should_merge else ()
    )


async def test_pat_uses_contextual_expression_when_enabled() -> None:
    class FixedNudge:
        async def decide(
            self, *, agent_id: str, channel_user_id: str, conversation_id: str
        ) -> NudgeDecision:
            return NudgeDecision(verdict=NudgeVerdict.REPLY, text="哎，我在这儿呢")

    class Expression:
        async def express(
            self, *, history: str, persona: str, seed: str = "", declined: bool = False
        ) -> NudgeExpression:
            assert "上一句" in history
            assert persona
            return NudgeExpression(text="看到了，我接着你刚才那句", status="generated")

    producer = FakeProduce(result=sendable())
    history = FakeHistory(
        rows=[
            HistoryMessage(
                message_id="conv-1:1",
                sender_channel_user_id="u1",
                occurred_at=NOW - timedelta(seconds=5),
                content={"parts": [{"type": "text", "text": "上一句"}]},
            )
        ]
    )
    subject = AutoReplyWorker(
        source=FakeSource(
            rows=[
                pending(
                    content={
                        "parts": [
                            {
                                "type": "system",
                                "event": "message.patted",
                                "text": "有人拍了拍你",
                            }
                        ],
                        "mentions": [{"kind": "user", "channel_user_id": AGENT}],
                    }
                )
            ]
        ),
        history=history,
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=replace(CONFIG, contextual_nudge_enabled=True),
        nudge=cast(NudgeResponder, FixedNudge()),
        nudge_expression=cast(Any, Expression()),
    )

    await subject.run_once()

    assert len(producer.commands) == 1
    assert producer.commands[0].forced_reply == "看到了，我接着你刚才那句"


def test_text_is_none_when_only_media_parts() -> None:
    command = to_produce_command(
        pending(content={"parts": [{"type": "image", "media_ref": "m/1.jpg"}], "mentions": []}),
        config=CONFIG,
    )

    assert command.signal.text is None


def test_mention_requires_exact_agent_identity() -> None:
    """@ 了别人不算指向 Agent —— 否则群里每句话都会把 Agent 叫起来。"""
    others = to_produce_command(
        pending(
            content={
                "parts": [{"type": "text", "text": "老王你看下"}],
                "mentions": [{"kind": "user", "channel_user_id": "wxid_wang"}],
            }
        ),
        config=CONFIG,
    )
    mine = to_produce_command(
        pending(
            content={
                "parts": [{"type": "text", "text": "你看下"}],
                "mentions": [{"kind": "user", "channel_user_id": AGENT}],
            }
        ),
        config=CONFIG,
    )

    assert others.signal.mentioned is False
    assert mine.signal.mentioned is True


def test_mention_all_is_not_treated_as_directed() -> None:
    """群里 @所有人 很频繁，当成 @ 我会让 Agent 对每条公告都跳出来。"""
    command = to_produce_command(
        pending(
            content={
                "parts": [{"type": "text", "text": "周会改到下午三点"}],
                "mentions": [{"kind": "all", "channel_user_id": "wxid_someone"}],
            }
        ),
        config=CONFIG,
    )

    assert command.signal.mentioned is False
    assert command.signal.is_directed is False


def test_quote_of_agent_sets_replies_to_agent() -> None:
    command = to_produce_command(
        pending(
            content={
                "parts": [
                    {"type": "quote", "quoted_text": "先清日志", "quoted_sender_id": AGENT},
                    {"type": "text", "text": "那要是清完还满呢"},
                ]
            }
        ),
        config=CONFIG,
    )

    assert command.signal.replies_to_agent is True


def test_quote_of_someone_else_does_not_count() -> None:
    command = to_produce_command(
        pending(
            content={
                "parts": [
                    {"type": "quote", "quoted_text": "先清日志", "quoted_sender_id": "wxid_other"},
                    {"type": "text", "text": "那要是清完还满呢"},
                ]
            }
        ),
        config=CONFIG,
    )

    assert command.signal.replies_to_agent is False


def test_quoting_your_own_message_is_not_talking_to_someone_else() -> None:
    """回归 2026-11-09 真机：群里引用**自己**发的表情问「这个图好玩吗」。

    旧判据只看"引用的不是她"，于是判成 `addressed_to_other`，
    **带引用的消息整批被无视**（`:927`/`:929` 都是这么被吞掉的）。
    """
    command = to_produce_command(
        pending(
            sender_channel_user_id="u1",
            content={
                "parts": [
                    {"type": "quote", "quoted_text": "这个图好玩吗", "quoted_sender_id": "u1"},
                    {"type": "text", "text": "那这个帅吗"},
                ]
            },
        ),
        config=CONFIG,
    )

    assert command.signal.mentions_other is False


def test_quoting_a_third_party_still_counts_as_talking_to_someone_else() -> None:
    command = to_produce_command(
        pending(
            sender_channel_user_id="u1",
            content={
                "parts": [
                    {"type": "quote", "quoted_text": "先这样", "quoted_sender_id": "u2"},
                    {"type": "text", "text": "你看下这个报错"},
                ]
            },
        ),
        config=CONFIG,
    )

    assert command.signal.mentions_other is True


def test_direct_conversation_marks_direct_message() -> None:
    direct = to_produce_command(pending(conversation_kind=ConversationKind.DIRECT), config=CONFIG)
    group = to_produce_command(pending(conversation_kind=ConversationKind.GROUP), config=CONFIG)

    assert direct.signal.is_direct_message is True
    assert group.signal.is_direct_message is False


def test_conversation_segment_flag_is_carried_to_production_command() -> None:
    enabled = replace(CONFIG, conversation_segments_enabled=True)

    assert to_produce_command(pending(), config=CONFIG).conversation_segments_enabled is False
    assert to_produce_command(pending(), config=enabled).conversation_segments_enabled is True


def test_conversation_scope_is_carried_over() -> None:
    """回复要能路由回同一个渠道实例，否则 outbox 消息投到别人那儿。"""
    command = to_produce_command(
        pending(tenant_id="t9", workspace_id=None, channel_instance_id="wx-7"), config=CONFIG
    )

    assert command.tenant_id == "t9"
    assert command.workspace_id is None
    assert command.channel_instance_id == "wx-7"
    assert command.channel_type == "wechat_desktop"


def test_config_rejects_empty_agent_identity() -> None:
    """没有自身身份就分不清"别人说的"和"我刚说的"，会自问自答。"""
    with pytest.raises(ValueError, match="agent_channel_user_id"):
        AutoReplyConfig(agent_channel_user_id="")


# ------------------------------------------------------------ 人设分场景


def test_direct_conversation_uses_direct_rules() -> None:
    """私聊必须用「自然对话」人设。

    这是真实踩过的坑：私聊里对方说「晚上好啊」，若沿用群聊那份
    "只回答与工作、技术相关的具体问题"，模型会判定"纯寒暄不值得回复"
    而沉默——真人体验是"装死"。
    """
    command = to_produce_command(pending(conversation_kind=ConversationKind.DIRECT), config=CONFIG)

    assert command.stable.rules == DIRECT_RULES
    assert "寒暄" in command.stable.rules


def test_group_conversation_uses_group_rules() -> None:
    command = to_produce_command(pending(conversation_kind=ConversationKind.GROUP), config=CONFIG)

    assert command.stable.rules == GROUP_RULES
    assert command.stable.rules != DIRECT_RULES


def test_rules_for_dispatches_on_kind() -> None:
    assert CONFIG.rules_for(ConversationKind.DIRECT) == DIRECT_RULES
    assert CONFIG.rules_for(ConversationKind.GROUP) == GROUP_RULES
    assert CONFIG.rules_for(ConversationKind.CHANNEL) == GROUP_RULES


def test_group_rules_answer_questions_without_fixed_nickname_script() -> None:
    """昵称互动是角色表达，具体问题仍必须答；不再强制同一句纠正。"""
    assert "必须先回答具体问题" in GROUP_RULES
    assert "不强制固定纠正句" in GROUP_RULES
    assert "普通昵称打趣不是恶意辱骂" in GROUP_RULES
    assert "是鲸鱼宝宝啦" not in GROUP_RULES


def test_max_chars_is_carried_into_command() -> None:
    """字数上限必须走配置。硬编码 200 时实测回复 191/198 字反复撞线被截断。"""
    config = AutoReplyConfig(agent_channel_user_id=AGENT, max_chars=600, group_max_chars=120)

    direct = to_produce_command(pending(conversation_kind=ConversationKind.DIRECT), config=config)
    group = to_produce_command(pending(conversation_kind=ConversationKind.GROUP), config=config)

    assert direct.max_chars == 600
    assert group.max_chars == 120


def test_group_replies_are_shorter_than_direct_by_default() -> None:
    """群聊上限必须短于私聊，且不能让打字时延撞上 90s 上限。

    真机实测：群里被问「列一下 redis 内存满了该先看哪几个指标」，模型给了
    334 字，通道按 4 字/秒模拟打字要 83~104 秒 → 撞上 TYPING_MAX_SECONDS=90，
    结果**每次长回复都恰好等 90 秒**。固定时长本身就是最强的机器指纹。

    200 字 ÷ 4 字/秒 × 1.25 抖动上限 = 62.5 秒，仍撞不到 90；而评估集实测
    150 字时近两成回复被截断，所以按测量定 200 而不是按感觉。
    """
    config = AutoReplyConfig(agent_channel_user_id=AGENT)

    assert config.max_chars_for(ConversationKind.GROUP) == 200
    assert config.max_chars_for(ConversationKind.DIRECT) == 400
    assert config.max_chars_for(ConversationKind.GROUP) < config.max_chars_for(
        ConversationKind.DIRECT
    )
    assert config.max_chars_for(ConversationKind.GROUP) / 4.0 * 1.25 < 90.0


def test_group_max_chars_must_be_positive() -> None:
    with pytest.raises(ValueError):
        AutoReplyConfig(agent_channel_user_id=AGENT, group_max_chars=0)


# ------------------------------------------------------------ 对话历史


def history_message(text: str, *, sender: str) -> HistoryMessage:
    return HistoryMessage(
        message_id=f"m-{text}",
        sender_channel_user_id=sender,
        occurred_at=NOW,
        content={"parts": [{"type": "text", "text": text}]},
    )


def test_render_history_marks_who_said_what() -> None:
    """不标发言人时，模型会把 Agent 自己上一轮的答案当成用户提问再答一遍。"""
    rendered = render_history(
        [
            history_message("Redis 内存满了怎么办", sender="wxid_friend"),
            history_message("先查 bigkeys", sender=AGENT),
            history_message("那要是清完还满呢", sender="wxid_friend"),
        ],
        agent_id=AGENT,
    )

    assert rendered.splitlines() == [
        "对方: Redis 内存满了怎么办",
        "我: 先查 bigkeys",
        "对方: 那要是清完还满呢",
    ]


def test_render_history_keeps_placeholders_for_media() -> None:
    """非文本消息渲染成占位而不是丢弃，否则模型会以为那段对话不存在。"""
    rendered = render_history(
        [
            HistoryMessage(
                message_id="m-1",
                sender_channel_user_id="wxid_friend",
                occurred_at=NOW,
                content={"parts": [{"type": "image", "media_ref": "m/1.jpg"}]},
            )
        ],
        agent_id=AGENT,
    )

    assert rendered == "对方: [图片]"


def test_render_history_shows_what_she_saw_in_an_earlier_picture() -> None:
    """她看过的那张图必须留下印象，否则下一轮只剩 [图片]——用户体感是失忆。"""
    rendered = render_history(
        [
            HistoryMessage(
                message_id="m-1",
                sender_channel_user_id="wxid_friend",
                occurred_at=NOW,
                content={
                    "parts": [
                        {"type": "image", "media_ref": "m/1.jpg"},
                        {
                            "type": "system",
                            "event": "media.observed",
                            "text": "一只橘猫趴在键盘上",
                        },
                    ]
                },
            )
        ],
        agent_id=AGENT,
    )

    assert rendered == "对方: [图片] （你当时看到过：一只橘猫趴在键盘上）"


def test_render_history_keeps_quoted_text() -> None:
    """引用段带着被引用的原文，丢掉会让"回复某句"失去语义。"""
    rendered = render_history(
        [
            HistoryMessage(
                message_id="m-1",
                sender_channel_user_id="wxid_friend",
                occurred_at=NOW,
                content={
                    "parts": [
                        {"type": "quote", "quoted_text": "先清日志"},
                        {"type": "text", "text": "清完了还是满"},
                    ]
                },
            )
        ],
        agent_id=AGENT,
    )

    assert "先清日志" in rendered
    assert "清完了还是满" in rendered


async def test_run_once_injects_history_before_current_message() -> None:
    """历史必须显式排除当前这条，否则 Prompt 里会有两份副本。"""
    history = FakeHistory(rows=[history_message("上一句", sender="wxid_friend")])
    produce = FakeProduce(result=sendable())

    await worker(FakeSource(rows=[pending()]), produce, history=history).run_once()

    assert len(history.calls) == 1
    assert history.calls[0]["cursor"].message_id == "conv-1:1"
    assert history.calls[0]["cursor"].occurred_at == NOW
    assert history.calls[0]["limit"] == CONFIG.history_limit
    assert "上一句" in produce.commands[0].recent_messages
    # 具体标签取决于会话类型（私聊=对方，群聊=成员N），这里只验"确实带上了发言人"。
    assert produce.commands[0].recent_messages.startswith(("对方", "成员"))


def test_addressed_label_matches_history_numbering() -> None:
    """当前发言人的称呼必须与历史里的编号一致。

    历史里是「成员2」、提问里却是「成员1」，比不标更糟——模型会答错人。
    """
    messages = [
        history_message("我住成都", sender="wxid_a"),
        history_message("我住杭州", sender="wxid_b"),
        history_message("知道了", sender=AGENT),
    ]

    first = addressed_label(messages, agent_id=AGENT, sender_id="wxid_a", conjunction_members=True)
    second = addressed_label(messages, agent_id=AGENT, sender_id="wxid_b", conjunction_members=True)
    self_label = addressed_label(
        messages, agent_id=AGENT, sender_id=AGENT, conjunction_members=True
    )

    assert first == "成员1"
    assert second == "成员2"
    assert self_label == "我"


def test_addressed_label_in_direct_chat_is_plain() -> None:
    messages = [history_message("在吗", sender="wxid_a")]

    label = addressed_label(messages, agent_id=AGENT, sender_id="wxid_a", conjunction_members=False)

    assert label == "对方"


def test_group_history_distinguishes_members() -> None:
    """群聊里全员标"对方"会让模型把不同人的事当成同一个人。

    私聊保持 ``对方``：那里只有一个对方，编号只是噪音。
    """
    messages = [
        history_message("我住成都", sender="wxid_a"),
        history_message("我住杭州", sender="wxid_b"),
        history_message("知道了", sender=AGENT),
    ]

    direct = render_history(messages, agent_id=AGENT)
    group = render_history(messages, agent_id=AGENT, conjunction_members=True)

    assert direct.count("对方:") == 2
    assert "成员1: 我住成都" in group
    assert "成员2: 我住杭州" in group
    assert "我: 知道了" in group


def test_group_history_uses_display_names() -> None:
    """有名字就用名字：只给「成员1/成员2」时，模型分得清谁在说，分不清谁是谁。

    真机症状（2026-11-23）：介绍过的人第二天问「XX 是谁」，她答"没听过"。
    """
    messages = [
        history_message("我住成都", sender="wxid_a"),
        history_message("我住杭州", sender="wxid_b"),
        history_message("知道了", sender=AGENT),
    ]

    rendered = render_history(
        messages,
        agent_id=AGENT,
        conjunction_members=True,
        names={"wxid_a": "茶云", "wxid_b": "Blue"},
    )

    assert rendered.splitlines() == ["茶云: 我住成都", "Blue: 我住杭州", "我: 知道了"]


def test_group_history_keeps_member_index_for_duplicate_names() -> None:
    """同名两人必须还能分开，否则用名字反而比编号更容易混人。"""
    messages = [
        history_message("我住成都", sender="wxid_a"),
        history_message("我住杭州", sender="wxid_b"),
    ]

    rendered = render_history(
        messages,
        agent_id=AGENT,
        conjunction_members=True,
        names={"wxid_a": "小李", "wxid_b": "小李"},
    )

    assert rendered.splitlines() == ["小李(成员1): 我住成都", "小李(成员2): 我住杭州"]


def test_missing_name_falls_back_to_member_index() -> None:
    messages = [history_message("在吗", sender="wxid_a"), history_message("嗯", sender="wxid_b")]

    rendered = render_history(
        messages, agent_id=AGENT, conjunction_members=True, names={"wxid_a": "茶云"}
    )

    assert rendered.splitlines() == ["茶云: 在吗", "成员2: 嗯"]


def test_addressed_label_uses_name_outside_history() -> None:
    """本轮发言人不在历史里时也要用名字：否则「谁在问」就又变成编号了。"""
    messages = [history_message("我住成都", sender="wxid_a")]

    label = addressed_label(
        messages,
        agent_id=AGENT,
        sender_id="wxid_new",
        conjunction_members=True,
        names={"wxid_a": "茶云", "wxid_new": "少萝"},
    )

    assert label == "少萝"


async def test_run_once_labels_group_history_with_names() -> None:
    history = FakeHistory(rows=[history_message("上一句", sender="u1")])
    produce = FakeProduce(result=sendable())

    await worker(
        FakeSource(rows=[pending()]),
        produce,
        history=history,
        display_names=FakeDisplayNames({"u1": "茶云"}),
    ).run_once()

    assert produce.commands[0].recent_messages.startswith("茶云:")


async def test_history_disabled_when_limit_is_zero() -> None:
    history = FakeHistory(rows=[history_message("上一句", sender="wxid_friend")])
    produce = FakeProduce(result=sendable())
    config = AutoReplyConfig(
        agent_channel_user_id=AGENT,
        history_limit=0,
        think_delay_seconds=(0.0, 0.0),
        merge_quiet_seconds=0.0,
    )

    await worker(FakeSource(rows=[pending()]), produce, config=config, history=history).run_once()

    assert history.calls == []
    assert produce.commands[0].recent_messages == ""


async def test_history_failure_does_not_block_reply() -> None:
    """历史是增强项：查不到最多答得笨，抛出去会让消息永远卡在 pending。"""
    history = FakeHistory(error=RuntimeError("db down"))
    produce = FakeProduce(result=sendable())

    tick = await worker(FakeSource(rows=[pending()]), produce, history=history).run_once()

    assert tick.error is None
    assert tick.replied is True
    assert produce.commands[0].recent_messages == ""


# ------------------------------------------------------------------ 召回


@dataclass
class FakeRecall:
    """``EpisodicRecall`` 的替身，记录调用参数并回放预置结果。"""

    hits: list[RecalledMessage] = field(default_factory=list)
    across_hits: list[RecalledMessage] = field(default_factory=list)
    across_calls: list[dict[str, Any]] = field(default_factory=list)
    recall_calls: list[dict[str, Any]] = field(default_factory=list)
    indexed: list[tuple[str, ...]] = field(default_factory=list)
    error: Exception | None = None

    async def index(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        messages: Sequence[HistoryMessage],
        raise_on_failure: bool = False,
    ) -> int:
        self.indexed.append(tuple(item.message_id for item in messages))
        return len(messages)

    async def recall(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        query: str,
        exclude_message_ids: Sequence[str] = (),
        limit: int = 5,
        senders: Sequence[str] | None = None,
    ) -> Sequence[RecalledMessage]:
        self.recall_calls.append(
            {
                "conversation_id": conversation_id,
                "query": query,
                "senders": None if senders is None else tuple(senders),
                "exclude": tuple(exclude_message_ids),
                "limit": limit,
            }
        )
        if self.error is not None:
            raise self.error
        return self.hits

    async def recall_across(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        query: str,
        sender: str,
        exclude_message_ids: Sequence[str] = (),
        limit: int = 5,
    ) -> Sequence[RecalledMessage]:
        self.across_calls.append(
            {
                "conversation_id": conversation_id,
                "query": query,
                "sender": sender,
                "exclude": tuple(exclude_message_ids),
                "limit": limit,
            }
        )
        if self.error is not None:
            raise self.error
        return self.across_hits


def recalled(text: str, *, sender: str = "wxid_friend") -> RecalledMessage:
    return RecalledMessage(
        message_id=f"m-{text}",
        sender_channel_user_id=sender,
        occurred_at=NOW - timedelta(days=3),
        text=text,
    )


async def test_recall_reaches_the_prompt_and_excludes_recent_window() -> None:
    """召回结果必须真的进 Prompt，且要把最近窗口的消息排除掉。

    不排除的话同一句话会在「更早的相关对话」和「最近对话」里各出现一次，
    模型容易理解成"他说了两遍"。
    """
    history = FakeHistory(rows=[history_message("上一句", sender="wxid_friend")])
    recall = FakeRecall(hits=[recalled("我三天前说过在学摄影")])
    produce = FakeProduce(result=sendable())

    await worker(FakeSource(rows=[pending()]), produce, history=history, recall=recall).run_once()

    assert recall.recall_calls[0]["query"] == "磁盘满了怎么处理"
    assert set(recall.recall_calls[0]["exclude"]) == {"m-上一句", "conv-1:1"}
    assert "我三天前说过在学摄影" in produce.commands[0].recalled_messages


async def test_current_message_is_indexed_after_deciding() -> None:
    recall = FakeRecall()
    produce = FakeProduce(result=sendable())

    await worker(FakeSource(rows=[pending()]), produce, recall=recall).run_once()

    assert recall.indexed == [("conv-1:1",)]


async def test_index_failure_does_not_block_reply() -> None:
    """索引是为了将来，它失败不该让这条消息被当成处理失败而重试。"""

    class BrokenIndex(FakeRecall):
        async def index(self, **kwargs: Any) -> int:
            raise RuntimeError("pgvector down")

    produce = FakeProduce(result=sendable())

    tick = await worker(FakeSource(rows=[pending()]), produce, recall=BrokenIndex()).run_once()

    assert tick.error is None
    assert tick.replied is True


async def test_durable_observation_retries_memory_and_index_failures() -> None:
    class FailedMemory:
        async def source_invalidated(self, **kwargs: Any) -> bool:
            return False

        async def observe(self, **kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(error="unexpected", source_blocked=False)

    memory_worker = worker(
        FakeSource(rows=[]),
        FakeProduce(),
        memory=FailedMemory(),
    )
    with pytest.raises(RuntimeError, match="memory_observation_failed"):
        await memory_worker.observe_persisted_message(
            pending(),
            raise_on_failure=True,
        )

    class BrokenIndex(FakeRecall):
        async def index(self, **kwargs: Any) -> int:
            raise RuntimeError("pgvector down")

    index_worker = worker(
        FakeSource(rows=[]),
        FakeProduce(),
        recall=BrokenIndex(),
    )
    with pytest.raises(RuntimeError, match="pgvector down"):
        await index_worker.observe_persisted_message(
            pending(),
            raise_on_failure=True,
        )

    class FailedReflection:
        async def run(self, **kwargs: Any) -> int:
            raise RuntimeError("reflection unavailable")

    reflection_worker = worker(
        FakeSource(rows=[]),
        FakeProduce(),
        reflection=FailedReflection(),
    )
    with pytest.raises(RuntimeError, match="reflection unavailable"):
        await reflection_worker.observe_persisted_message(
            pending(),
            include_reflection=True,
            raise_on_failure=True,
        )


async def test_billing_error_during_vector_index_keeps_the_rest_of_observation() -> None:
    class RejectedIndex(FakeRecall):
        async def index(self, **kwargs: Any) -> int:
            raise EmbeddingCallError("provider charged no credit", retryable=False, status=402)

    store = FakeEncounterStore()
    agent = worker(
        FakeSource(rows=[]),
        FakeProduce(),
        recall=RejectedIndex(),
        encounters=EncounterTracker(store, agent_channel_user_id=AGENT),
    )
    await agent.observe_persisted_message(pending(), raise_on_failure=True)
    assert [item["subject_channel_user_id"] for item in store.touches] == ["u1"]


@pytest.mark.parametrize("blocked_before_extraction", [True, False])
async def test_invalidated_source_is_skipped_without_retry_or_other_observers(
    blocked_before_extraction: bool,
) -> None:
    class BlockedMemory:
        def __init__(self) -> None:
            self.observed = False

        async def source_invalidated(self, **kwargs: Any) -> bool:
            return blocked_before_extraction

        async def observe(self, **kwargs: Any) -> SimpleNamespace:
            self.observed = True
            return SimpleNamespace(error=None, source_blocked=True)

    class Reflection:
        def __init__(self) -> None:
            self.called = False

        async def run(self, **kwargs: Any) -> int:
            self.called = True
            return 0

    memory = BlockedMemory()
    episodes = FakeEpisodes()
    recall = FakeRecall()
    reflection = Reflection()
    subject = worker(
        FakeSource(rows=[]),
        FakeProduce(),
        memory=memory,
        episodes=episodes,
        recall=recall,
        reflection=reflection,
    )

    await subject.observe_persisted_message(
        pending(),
        include_reflection=True,
        raise_on_failure=True,
    )
    assert memory.observed is not blocked_before_extraction
    assert not episodes.events
    assert not recall.indexed
    assert not reflection.called


async def test_source_fence_skips_writing_untracked_reflections() -> None:
    class Reflection:
        def __init__(self) -> None:
            self.called = False

        async def run(self, **kwargs: Any) -> int:
            self.called = True
            return 0

    reflection = Reflection()
    subject = worker(
        FakeSource(rows=[]),
        FakeProduce(),
        config=replace(CONFIG, memory_corrections_enabled=True),
        reflection=reflection,
    )

    await subject.observe_persisted_message(
        pending(),
        include_reflection=True,
    )

    assert not reflection.called


async def test_history_echo_causes_are_carried_to_response_preflight() -> None:
    class Memory:
        async def describe(self, **kwargs: Any) -> str:
            return ""

        async def source_invalidated(self, **kwargs: Any) -> bool:
            return False

        async def observe(self, **kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(error=None, source_blocked=False)

    history = FakeHistory(
        rows=[
            HistoryMessage(
                message_id="agent-echo",
                sender_channel_user_id="wxid_self",
                occurred_at=NOW - timedelta(seconds=2),
                content={"parts": [{"type": "text", "text": "你之前说喜欢露营"}]},
                source_message_ids=("original-source",),
            )
        ]
    )
    producer = FakeProduce(result=silent())
    subject = worker(
        FakeSource(rows=[pending()]),
        producer,
        config=replace(CONFIG, memory_corrections_enabled=True),
        history=history,
        memory=Memory(),
        memory_corrector=FakeMemoryCorrector(),
    )

    await subject.run_once()

    assert producer.commands
    assert "msg:original-source" in producer.commands[0].memory_source_refs


async def test_source_guard_drops_unlinked_legacy_agent_echoes_from_history() -> None:
    class Memory:
        async def describe(self, **kwargs: Any) -> str:
            return ""

        async def source_invalidated(self, **kwargs: Any) -> bool:
            return False

        async def observe(self, **kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(error=None, source_blocked=False)

    history = FakeHistory(
        rows=[
            HistoryMessage(
                message_id="legacy-agent-echo",
                sender_channel_user_id="wxid_self",
                occurred_at=NOW - timedelta(seconds=2),
                content={"parts": [{"type": "text", "text": "unsupported old statement"}]},
            ),
            HistoryMessage(
                message_id="user-history",
                sender_channel_user_id="u1",
                occurred_at=NOW - timedelta(seconds=1),
                content={"parts": [{"type": "text", "text": "user asks"}]},
            ),
        ]
    )
    producer = FakeProduce(result=silent())
    subject = worker(
        FakeSource(rows=[pending()]),
        producer,
        config=replace(CONFIG, memory_corrections_enabled=True),
        history=history,
        memory=Memory(),
        memory_corrector=FakeMemoryCorrector(),
    )

    await subject.run_once()

    assert producer.commands
    assert "unsupported old statement" not in producer.commands[0].recent_messages
    assert "user asks" in producer.commands[0].recent_messages


async def test_source_fence_lookup_failure_retries_a_durable_observation() -> None:
    class BrokenFence:
        async def source_invalidated(self, **kwargs: Any) -> bool:
            raise RuntimeError("source fence unavailable")

    subject = worker(FakeSource(rows=[]), FakeProduce(), memory=BrokenFence())
    with pytest.raises(RuntimeError, match="source fence unavailable"):
        await subject.observe_persisted_message(pending(), raise_on_failure=True)


async def test_recall_failure_does_not_block_reply() -> None:
    recall = FakeRecall(error=RuntimeError("embedding down"))
    produce = FakeProduce(result=sendable())

    tick = await worker(FakeSource(rows=[pending()]), produce, recall=recall).run_once()

    assert tick.error is None
    assert produce.commands[0].recalled_messages == ""


async def test_recall_skipped_for_low_information_message() -> None:
    """拿「嗯」去算相似度只会捞回一堆无关内容，不如不召。"""
    recall = FakeRecall(hits=[recalled("很久以前的一句话")])
    produce = FakeProduce(result=sendable())

    await worker(
        FakeSource(rows=[pending(content={"parts": [{"type": "text", "text": "嗯"}]})]),
        produce,
        recall=recall,
    ).run_once()

    assert recall.recall_calls == []
    assert produce.commands[0].recalled_messages == ""


async def test_group_recall_is_scoped_to_the_speaker() -> None:
    """群里回答 A 时不能召回 B 说过的话。

    召回结果会进证据池，B 的消息被当成"A 的陈述"的证据时核验会误判通过，
    模型也会把 B 的情况安到 A 头上。
    """
    recall = FakeRecall(hits=[recalled("别人的一句话")])
    produce = FakeProduce(result=sendable())
    group_item = pending(conversation_kind=ConversationKind.GROUP, sender_channel_user_id="u1")

    await worker(FakeSource(rows=[group_item]), produce, recall=recall).run_once()

    assert recall.recall_calls[0]["senders"] == ("u1", AGENT)


async def test_direct_recall_has_no_sender_filter() -> None:
    """私聊只有两个发言人，加过滤是白增一层条件。"""
    recall = FakeRecall(hits=[])
    produce = FakeProduce(result=sendable())
    direct_item = pending(conversation_kind=ConversationKind.DIRECT)

    await worker(FakeSource(rows=[direct_item]), produce, recall=recall).run_once()

    assert recall.recall_calls[0]["senders"] is None


async def test_recall_disabled_when_limit_is_zero() -> None:
    recall = FakeRecall(hits=[recalled("很久以前的一句话")])
    produce = FakeProduce(result=sendable())
    config = AutoReplyConfig(
        agent_channel_user_id=AGENT,
        recall_limit=0,
        think_delay_seconds=(0.0, 0.0),
        merge_quiet_seconds=0.0,
    )

    await worker(FakeSource(rows=[pending()]), produce, config=config, recall=recall).run_once()

    assert recall.recall_calls == []
    assert produce.commands[0].recalled_messages == ""


# ------------------------------------------------------------ 遗忘门


@dataclass
class FakeForgetGate:
    """``MemoryForgetGate`` 的替身。"""

    result: Any = None
    error: Exception | None = None
    calls: list[str] = field(default_factory=list)

    async def intercept(self, **kwargs: Any) -> Any:
        self.calls.append(str(kwargs["text"]))
        if self.error is not None:
            raise self.error
        return self.result


@dataclass
class FakeCommitmentGate:
    result: Any = None
    description: str = ""
    source_refs: tuple[str, ...] = ()
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def intercept(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self.result

    async def describe(self, **kwargs: Any) -> str:
        return self.description

    async def source_references(self, **kwargs: Any) -> tuple[str, ...]:
        return self.source_refs


@dataclass
class FakeIntercept:
    reply: str
    action: str


class OrphanAdminGate:
    async def intercept(
        self, context: AdminMessageContext, *, allow_natural_language: bool = True
    ) -> AdminIntercept:
        return AdminIntercept(
            reply="没有待确认的名单操作，名单未修改。", reason_code="admin_confirmation_missing"
        )


@pytest.mark.parametrize("workflow", ["forget", "commitment", "none"])
async def test_orphan_admin_confirmation_defers_to_other_pending_workflows(workflow: str) -> None:
    intercept = FakeIntercept(reply="系统确认成功", action=f"{workflow}_executed")
    produce = FakeProduce(result=sendable())
    auto = AutoReplyWorker(
        source=FakeSource(rows=[pending(content={"parts": [{"type": "text", "text": "确定"}]})]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, produce),
        clock=FixedClock(),
        config=CONFIG,
        admin_gate=cast(AccessAdminGate, OrphanAdminGate()),
        forget_gate=FakeForgetGate(result=intercept if workflow == "forget" else None),
        commitments=FakeCommitmentGate(result=intercept if workflow == "commitment" else None),
    )
    tick = await auto.run_once()
    expected = "admin_confirmation_missing" if workflow == "none" else f"{workflow}_executed"
    assert tick.reason_code == expected
    assert produce.commands[0].system_action_code == expected
    assert produce.commands[0].forced_reply


async def test_admin_commands_and_confirmations_are_not_merged_into_other_text() -> None:
    auto = AutoReplyWorker(
        source=FakeSource(),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, FakeProduce()),
        clock=FixedClock(),
        config=MERGE_CONFIG,
        admin_gate=cast(AccessAdminGate, OrphanAdminGate()),
    )
    for text in ("把 小鱼 踢出白名单", "确认", "确定"):
        rows = burst("先聊一句", text, "再聊一句", conversation_kind=ConversationKind.DIRECT)
        turn = auto._select_turn(rows, rows[0])
        assert [item.message_id for item in turn.items] == [rows[0].message_id]
        assert not turn.dropped


async def test_forget_gate_reply_skips_the_llm_but_still_marks_decided() -> None:
    """遗忘确认必须回、且不经模型；但 chat_actions 仍要写。

    不写 chat_actions 这条消息就会被反复重扫、反复问一遍。
    """
    gate = FakeForgetGate(result=FakeIntercept(reply="要删掉「所在城市」吗？", action="asked"))
    produce = FakeProduce(result=silent())

    tick = await worker(FakeSource(rows=[pending()]), produce, forget_gate=gate).run_once()

    assert gate.calls == ["磁盘满了怎么处理"]
    assert produce.commands[0].forced_reply == "要删掉「所在城市」吗？"
    assert produce.commands[0].recent_messages == "", "系统回复不需要历史"
    assert produce.commands[0].memory == ""
    assert tick.reason_code == "asked"


async def test_forget_gate_miss_falls_through_to_normal_reply() -> None:
    gate = FakeForgetGate(result=None)
    produce = FakeProduce(result=sendable())

    tick = await worker(FakeSource(rows=[pending()]), produce, forget_gate=gate).run_once()

    assert gate.calls, "门仍要过一遍"
    assert produce.commands[0].forced_reply == ""
    assert tick.replied is True


async def test_forget_gate_failure_does_not_block_reply() -> None:
    """门坏了最多是"这句话没被当成遗忘请求"，不该让消息卡在 pending。"""
    gate = FakeForgetGate(error=RuntimeError("boom"))
    produce = FakeProduce(result=sendable())

    tick = await worker(FakeSource(rows=[pending()]), produce, forget_gate=gate).run_once()

    assert tick.error is None
    assert tick.replied is True
    assert produce.commands[0].forced_reply == ""


async def test_commitment_recording_uses_a_confirmed_forced_reply() -> None:
    gate = FakeCommitmentGate(
        result=FakeIntercept(
            reply="我准备记录，回复确认保存。",
            action="commitment_confirmation_requested",
        )
    )
    item = pending(
        content={
            "parts": [{"type": "text", "text": "记一下：小王欠我：一顿饭"}],
            "mentions": [],
        }
    )
    produce = FakeProduce(result=silent())

    tick = await worker(FakeSource(rows=[item]), produce, commitments=gate).run_once()

    assert gate.calls[0]["source_message_id"] == item.message_id
    assert produce.commands[0].forced_reply == "我准备记录，回复确认保存。"
    assert produce.commands[0].system_action_code == "commitment_confirmation_requested"
    assert tick.reason_code == "commitment_confirmation_requested"


async def test_open_commitments_are_passed_as_separate_context() -> None:
    gate = FakeCommitmentGate(description="小王欠你：一顿饭")
    produce = FakeProduce(result=sendable())

    await worker(FakeSource(rows=[pending()]), produce, commitments=gate).run_once()

    assert "小王欠你：一顿饭" in produce.commands[0].memory


# ------------------------------------------------------------------ worker


async def test_run_once_is_noop_when_nothing_pending() -> None:
    source, produce = FakeSource(), FakeProduce(result=sendable())

    tick = await worker(source, produce).run_once()

    assert tick.scanned == 0
    assert tick.message_id is None
    assert produce.commands == []


async def test_run_once_scopes_the_scan_window_and_excludes_self() -> None:
    source = FakeSource(rows=[pending()])
    produce = FakeProduce(result=sendable())

    await worker(source, produce).run_once()

    call = source.calls[0]
    assert call["since"] == NOW - timedelta(seconds=300)
    assert call["exclude_sender"] == AGENT
    assert call["limit"] == 1


async def test_run_once_produces_for_the_oldest_message() -> None:
    """一次只决定一条：多条回复同时涌向通道正是风控最敏感的模式。"""
    older = pending(message_id="conv-1:1")
    newer = pending(message_id="conv-1:2")
    source = FakeSource(rows=[older, newer])
    produce = FakeProduce(result=sendable())

    tick = await worker(source, produce).run_once()

    assert len(produce.commands) == 1
    assert produce.commands[0].message.message_id == "conv-1:1"
    assert tick.replied is True
    assert tick.reason_code == "direct_mention"


async def test_run_once_reports_silent_decision() -> None:
    source = FakeSource(rows=[pending()])
    produce = FakeProduce(result=silent())

    tick = await worker(source, produce).run_once()

    assert tick.replied is False
    assert tick.reason_code == "no_signal"
    # 决策写进 chat_actions 了，这条消息下一轮不该再被扫到。
    assert tick.error is None


async def test_retryable_failure_keeps_message_pending() -> None:
    """上游抖动（可重试）不能标记已处理，否则整条消息被静默吞掉。"""
    source = FakeSource(rows=[pending()])
    produce = FakeProduce(
        result=Err(LlmUnavailableError("模型 503", retryable=True)),
    )

    tick = await worker(source, produce).run_once()

    assert tick.replied is False
    assert tick.error == "llm_unavailable"
    assert produce.abandoned == [], "可重试的失败不写 chat_actions，下轮再试"


async def test_non_retryable_failure_is_abandoned_to_stop_retry_storm() -> None:
    """模型输出不合协议重试一万次也一样，必须标记已决策切断重试。

    实测：``max_chars`` 放宽到 400 但 ``max_output_tokens`` 仍是 400 时，
    模型写到一半被砍、JSON 半截、解析失败，于是每秒重试一次、连烧 4 次调用。
    """
    source = FakeSource(rows=[pending()])
    produce = FakeProduce(result=Err(InvalidValueError("模型输出不符合约定格式")))

    tick = await worker(source, produce).run_once()

    assert tick.replied is False
    assert tick.error is None
    assert tick.reason_code == "generation_failed:invalid_value"
    assert produce.abandoned == ["generation_failed:invalid_value"]


async def test_worker_no_longer_pays_think_delay_before_deciding() -> None:
    """拟人延迟只属于"确实要开口"的那条路，worker 不再为空转等它。

    2026-11-20 事故：延迟放在所有判定之前，于是每条"决定不接"的消息也白等
    2~8 秒、占着单会话串行 lane（实测每条 11.3 秒，其中 122/239 条最终没说话），
    把后面 @ 她的消息压到 4~9 分钟之后才轮到。真正执行延迟的是
    ``ReplyPipeline``——只有 ``should_reply`` 为真时才会调用。
    """
    slept: list[float] = []
    source = FakeSource(rows=[pending()])
    produce = FakeProduce(result=sendable())
    config = AutoReplyConfig(
        agent_channel_user_id=AGENT,
        think_delay_seconds=(4.0, 18.0),
        random_seed=7,
        # 聚合窗口关掉：这条用例只关心"worker 还会不会自己睡"
        merge_quiet_seconds=0.0,
    )

    await worker_with_sleep(source, produce, slept, config).run_once()

    assert slept == []


async def test_think_delay_is_zero_when_disabled() -> None:
    slept: list[float] = []
    source = FakeSource(rows=[pending()])
    produce = FakeProduce(result=sendable())

    await worker_with_sleep(source, produce, slept).run_once()

    assert slept == []


async def test_think_delay_does_not_fire_when_nothing_pending() -> None:
    """没有消息时不该空等，否则轮询周期会被无谓拉长。"""
    slept: list[float] = []
    config = AutoReplyConfig(
        agent_channel_user_id=AGENT, think_delay_seconds=(4.0, 18.0), random_seed=7
    )

    await worker_with_sleep(FakeSource(), FakeProduce(result=sendable()), slept, config).run_once()

    assert slept == []


async def test_think_delay_config_rejects_inverted_range() -> None:
    with pytest.raises(ValueError, match="think_delay_seconds"):
        AutoReplyConfig(agent_channel_user_id=AGENT, think_delay_seconds=(10.0, 2.0))


async def test_run_forever_stops_promptly_when_event_is_set() -> None:
    source, produce = FakeSource(), FakeProduce(result=sendable())
    stop = asyncio.Event()
    task = asyncio.create_task(worker(source, produce).run_forever(interval_seconds=30, stop=stop))

    await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, timeout=2)

    assert source.calls, "首轮应立即扫描一次"


# ------------------------------------------------- W5 消息聚合（读完整再回）


def burst(*texts: str, **overrides: object) -> list[PendingMessage]:
    """同一会话里连续发出的若干条消息，批尾是最后一条。"""
    rows = []
    for index, text in enumerate(texts):
        base: dict[str, object] = {
            "message_id": f"conv-1:{index + 1}",
            "content": {"parts": [{"type": "text", "text": text}], "mentions": []},
            "channel_sequence": index + 1,
        }
        base.update(overrides)
        rows.append(pending(**base))
    return rows


#: 打开聚合的配置。``CONFIG`` 里聚合是关的（单测的 FixedClock 不前进，
#: 真等静默窗只会变成空转），要验证聚合的用例显式用这个。
MERGE_CONFIG = replace(CONFIG, merge_quiet_seconds=0.01)


def test_reply_decisions_not_interleaved_bubbles_define_partner_and_turn_count() -> None:
    replies = [
        ReplyTurn(
            message_id=f"u1:{index}",
            sender_channel_user_id="u1",
            occurred_at=NOW - timedelta(seconds=60 - index * 10),
        )
        for index in range(3)
    ]
    context = derive_turn_context(replies)
    assert context.partner_id == "u1"
    assert context.consecutive_agent_replies == 3
    assert context.last_agent_reply_at == replies[-1].occurred_at
    switched = derive_turn_context(
        [*replies, ReplyTurn(message_id="u2:1", sender_channel_user_id="u2", occurred_at=NOW)]
    )
    assert switched.partner_id == "u2"
    assert switched.consecutive_agent_replies == 1


async def test_queued_reply_allows_supplement_before_agent_message_is_recaptured() -> None:
    history = FakeHistory(
        rows=[
            HistoryMessage(
                message_id="random-sticker",
                sender_channel_user_id="other",
                occurred_at=NOW - timedelta(seconds=1),
                content={"parts": [{"type": "text", "text": "[表情]"}]},
            )
        ],
        replies=[
            ReplyTurn(
                message_id="previous-question",
                sender_channel_user_id="u1",
                occurred_at=NOW - timedelta(seconds=2),
            )
        ],
    )
    producer = FakeProduce(result=sendable())
    auto = worker(FakeSource(rows=[pending()]), producer, history=history)
    await auto.run_once()
    assert producer.commands[0].turn.partner_id == "u1"


async def test_reply_ledger_failure_is_visible_and_leaves_message_undecided() -> None:
    producer = FakeProduce(result=sendable())
    auto = worker(
        FakeSource(rows=[pending()]),
        producer,
        history=FakeHistory(reply_error=RuntimeError("ledger offline")),
    )
    result = await auto.run_once()
    assert result.error == "reply_turns_unavailable"
    assert not producer.commands and not producer.abandoned


async def test_private_chat_does_not_depend_on_group_reply_ledger() -> None:
    producer = FakeProduce(result=sendable())
    auto = worker(
        FakeSource(rows=[pending(conversation_kind=ConversationKind.DIRECT)]),
        producer,
        history=FakeHistory(reply_error=RuntimeError("group ledger unavailable")),
    )
    result = await auto.run_once()
    assert result.replied and not result.error
    assert len(producer.commands) == 1


def test_directed_group_turn_includes_same_sender_supplement_only_within_quiet_window() -> None:
    head = pending(
        content={
            "parts": [{"type": "text", "text": "@小鲸鱼\u2005他们欺负我"}],
            "mentions": [{"kind": "user", "channel_user_id": AGENT}],
        }
    )
    supplement = pending(
        message_id="conv-1:2",
        occurred_at=NOW + timedelta(seconds=6),
        content={"parts": [{"type": "text", "text": "帮我主持公道"}]},
    )
    turn = select_turn(
        [head, supplement], head=head, agent_id=AGENT, max_messages=5, quiet_seconds=6
    )
    assert [item.message_id for item in turn.items] == ["conv-1:1", "conv-1:2"]
    too_late = replace(supplement, occurred_at=NOW + timedelta(seconds=7))
    assert (
        len(
            select_turn(
                [head, too_late], head=head, agent_id=AGENT, max_messages=5, quiet_seconds=6
            ).items
        )
        == 1
    )


@pytest.mark.parametrize(
    "content",
    [
        {
            "parts": [{"type": "text", "text": "@别人\u2005你来"}],
            "mentions": [{"kind": "user", "channel_user_id": "other"}],
        },
        {"parts": [{"type": "quote", "quoted_sender_id": "other", "quoted_text": "来聊"}]},
    ],
)
def test_group_supplement_cannot_cross_other_recipient(content: dict[str, Any]) -> None:
    head = pending(content={"mentions": [{"kind": "user", "channel_user_id": AGENT}]})
    other = pending(message_id="conv-1:2", content=content)
    assert (
        len(
            select_turn(
                [head, other], head=head, agent_id=AGENT, max_messages=5, quiet_seconds=6
            ).items
        )
        == 1
    )


def test_group_control_is_a_standalone_batch_boundary() -> None:
    head = pending(content={"mentions": [{"kind": "user", "channel_user_id": AGENT}]})
    control = pending(
        message_id="conv-1:2",
        content={
            "parts": [{"type": "text", "text": "@小鲸鱼\u2005先潜水吧"}],
            "mentions": [{"kind": "user", "channel_user_id": AGENT}],
        },
    )
    auto = worker(
        FakeSource(),
        FakeProduce(),
        config=replace(MERGE_CONFIG, group_controls_enabled=True),
    )
    assert auto._select_turn([head, control], head).items == (head,)
    assert auto._select_turn([control, pending(message_id="conv-1:3")], control).items == (control,)


async def test_explicit_group_control_remains_available_when_monthly_budget_is_exhausted() -> None:
    async def spent() -> int:
        return 100

    head = pending(
        content={
            "parts": [{"type": "text", "text": "你先潜水吧"}],
            "mentions": [{"kind": "user", "channel_user_id": AGENT}],
        }
    )
    producer = FakeProduce(result=silent())
    history = FakeHistory(reply_error=RuntimeError("should not query the reply ledger"))
    auto = AutoReplyWorker(
        source=FakeSource(rows=[head]),
        history=history,
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=replace(CONFIG, group_controls_enabled=True),
        budget=MonthlyBudgetExceeded(
            spent, limit_micro_usd=1, interval_seconds=60, clock=FixedClock()
        ),
    )
    result = await auto.run_once()
    assert not result.error and result.covered == (head.message_id,)
    assert len(producer.commands) == 1
    assert producer.commands[0].group_controls_enabled


def test_select_turn_keeps_only_the_same_conversation() -> None:
    """跨会话合并会让 A 群的上下文被拿去回答 B 群。"""
    rows = [
        *burst("第一句"),
        pending(message_id="conv-2:9", conversation_id="conv-2"),
    ]

    turn = select_turn(rows, head=rows[0], agent_id=AGENT, max_messages=5)

    assert [item.message_id for item in turn.items] == ["conv-1:1"]


def test_select_turn_stops_at_first_undirected_message_in_a_group() -> None:
    """群里 ``@`` 之后别人聊自己的事，不该被当成"要回答的内容"。"""
    rows = [
        pending(
            message_id="conv-1:1",
            content={
                "parts": [{"type": "text", "text": "你看下这个"}],
                "mentions": [{"kind": "user", "channel_user_id": AGENT}],
            },
        ),
        pending(message_id="conv-1:2", sender_channel_user_id="u2"),  # 没点它
        pending(
            message_id="conv-1:3",
            content={
                "parts": [{"type": "text", "text": "再看这个"}],
                "mentions": [{"kind": "user", "channel_user_id": AGENT}],
            },
        ),
    ]

    turn = select_turn(rows, head=rows[0], agent_id=AGENT, max_messages=5)

    assert [item.message_id for item in turn.items] == ["conv-1:1"]


def test_select_interest_burst_uses_same_sender_and_quiet_gap() -> None:
    rows = burst(
        "晚上吃个火锅算了",
        "天气冷吃个火锅挺好的",
        "但是不知道吃什么锅",
    )
    rows[0] = replace(rows[0], occurred_at=NOW)
    rows[1] = replace(rows[1], occurred_at=NOW + timedelta(seconds=6.19))
    rows[2] = replace(rows[2], occurred_at=NOW + timedelta(seconds=10.32))

    first = select_interest_burst(
        rows,
        head=rows[0],
        agent_id=AGENT,
        max_messages=5,
        quiet_seconds=6.0,
    )
    later = select_interest_burst(
        rows[1:],
        head=rows[1],
        agent_id=AGENT,
        max_messages=5,
        quiet_seconds=6.0,
    )

    assert tuple(item.message_id for item in first.items) == ("conv-1:1",)
    assert tuple(item.message_id for item in later.items) == ("conv-1:2", "conv-1:3")


def test_select_interest_burst_stops_at_sender_switch_or_other_mention() -> None:
    rows = burst("火锅挺好", "我也想吃", "你们聊")
    rows[1] = replace(rows[1], sender_channel_user_id="u2")
    different_sender = select_interest_burst(
        rows,
        head=rows[0],
        agent_id=AGENT,
        max_messages=5,
        quiet_seconds=6.0,
    )
    rows[1] = replace(
        rows[1],
        sender_channel_user_id=rows[0].sender_channel_user_id,
        content={
            "parts": [{"type": "text", "text": "@张三 我也想吃"}],
            "mentions": [{"kind": "user", "channel_user_id": "u2"}],
        },
    )
    mentions_other = select_interest_burst(
        rows,
        head=rows[0],
        agent_id=AGENT,
        max_messages=5,
        quiet_seconds=6.0,
    )

    assert tuple(item.message_id for item in different_sender.items) == ("conv-1:1",)
    assert tuple(item.message_id for item in mentions_other.items) == ("conv-1:1",)


def test_select_turn_keeps_every_message_in_a_private_chat() -> None:
    """私聊里没有"别人在聊自己的事"，整批都要读。"""
    rows = burst("你看下", "服务器", "磁盘满了怎么处理", conversation_kind=ConversationKind.DIRECT)

    turn = select_turn(rows, head=rows[0], agent_id=AGENT, max_messages=5)

    assert len(turn) == 3


def test_select_turn_keeps_the_last_n_and_reports_the_rest_as_dropped() -> None:
    """一个人刷 7 句：取最后 5 条，更早的进 ``dropped`` 而不是悄悄丢掉。"""
    rows = burst(
        *[f"第{index}句" for index in range(1, 8)], conversation_kind=ConversationKind.DIRECT
    )

    turn = select_turn(rows, head=rows[0], agent_id=AGENT, max_messages=5)

    assert [item.message_id for item in turn.items] == [
        "conv-1:3",
        "conv-1:4",
        "conv-1:5",
        "conv-1:6",
        "conv-1:7",
    ]
    assert turn.dropped == ("conv-1:1", "conv-1:2")


async def test_burst_produces_one_generation_for_the_whole_turn() -> None:
    """连发 3 条只生成一次，正文是整批、批尾是回复对象。

    这就是「连着答采访」的正解：模型先把对方说的全部看完，再回一条。
    """
    source = FakeSource(
        rows=burst(
            "我想问下", "服务器磁盘满了", "怎么处理", conversation_kind=ConversationKind.DIRECT
        )
    )
    produce = FakeProduce(result=silent())

    await worker(source, produce, MERGE_CONFIG).run_once()

    assert len(produce.commands) == 1, "一批只允许一次生成"
    command = produce.commands[0]
    assert command.batch_size == 3
    assert command.message.message_id == "conv-1:3", "回的是批尾（最新那条）"
    assert command.merged_message_ids == ("conv-1:1", "conv-1:2")
    assert command.signal.text == "我想问下\n服务器磁盘满了\n怎么处理"


async def test_turn_evidence_contains_each_current_message_but_not_overflow() -> None:
    rows = burst(
        "溢出一",
        "溢出二",
        "我是创造者",
        "你在吗",
        "请回答",
        conversation_kind=ConversationKind.DIRECT,
    )
    produce = FakeProduce(result=silent())
    config = replace(MERGE_CONFIG, merge_max_messages=3)
    await worker(FakeSource(rows=rows), produce, config).run_once()

    command = produce.commands[0]
    assert {entry.ref: entry.text for entry in command.evidence} == {
        f"msg:{rows[2].message_id}": "我是创造者",
        f"msg:{rows[3].message_id}": "你在吗",
        f"msg:{rows[4].message_id}": "请回答",
    }
    assert command.overflow_message_ids == (rows[0].message_id, rows[1].message_id)


async def test_single_message_is_admitted_as_current_evidence() -> None:
    produce = FakeProduce(result=silent())
    await worker(FakeSource(rows=[pending()]), produce).run_once()
    assert [(item.ref, item.text) for item in produce.commands[0].evidence] == [
        ("msg:conv-1:1", "磁盘满了怎么处理")
    ]


async def test_interest_group_burst_uses_one_shadow_generation() -> None:
    rows = burst(
        "天气冷吃个火锅挺好的",
        "但是不知道吃什么锅",
        conversation_kind=ConversationKind.GROUP,
    )
    source = FakeSource(rows=rows)
    producer = FakeProduce(result=silent())
    preference_service = FakePreferenceService(hit=_hotpot_hit(0.71))
    clock = SteppingClock()

    async def advance(seconds: float) -> None:
        clock.advance(seconds)

    config = replace(
        OPEN_CONFIG,
        interest_shadow=True,
        merge_quiet_seconds=0.01,
        merge_max_wait_seconds=0.1,
    )
    worker = AutoReplyWorker(
        source=source,
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=clock,
        config=config,
        preferences=cast(Any, preference_service),
        sleep=advance,
    )

    await worker.run_once()

    assert len(producer.commands) == 1
    command = producer.commands[0]
    assert command.batch_size == 2
    assert command.message.message_id == "conv-1:2"
    assert command.merged_message_ids == ("conv-1:1",)
    assert command.signal.interest_score == 0.71
    assert command.shadow is True
    assert preference_service.batch_texts == [("天气冷吃个火锅挺好的", "但是不知道吃什么锅")]


async def test_single_message_waits_exactly_the_quiet_window() -> None:
    """单条消息也要等安静窗——只是等到就走，不会无限等。

    第一版只在"已经看到第二句"时才等，结果对方按 3~6 秒节奏连发三句时，
    第一句在我们决定时还是孤零零的一条，于是被单独回了。**半合并比不合并
    更难理解**，所以窗口是无条件的。
    """
    clock = SteppingClock()
    sleeps: list[float] = []

    async def record(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)

    config = replace(CONFIG, think_delay_seconds=(0.0, 0.0), merge_quiet_seconds=1.5)
    auto = AutoReplyWorker(
        source=FakeSource(rows=burst("只有一句", conversation_kind=ConversationKind.DIRECT)),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, FakeProduce(result=silent())),
        clock=clock,
        config=config,
        sleep=record,
    )

    await auto.run_once()

    assert sleeps == [1.5], "只等一个静默窗，不重复等"


@pytest.mark.parametrize("correction", [False, True])
async def test_voice_request_inherits_regular_merge_when_follow_up_arrives(
    correction: bool,
) -> None:
    clock = SteppingClock()
    sleeps: list[float] = []
    producer = FakeProduce(result=sendable())
    source = FakeSource(
        rows=burst(
            "用语音回我：今天吃什么呢？",
            channel_type="wechat_desktop",
            conversation_kind=ConversationKind.DIRECT,
        )
    )

    async def advance(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)
        if correction and len(sleeps) == 1:
            source.rows.append(
                pending(
                    message_id="conv-1:2",
                    channel_sequence=2,
                    occurred_at=clock.now(),
                    conversation_kind=ConversationKind.DIRECT,
                    content={"parts": [{"type": "text", "text": "用文字回我：吃面怎么样？"}]},
                )
            )

    worker = AutoReplyWorker(
        source=source,
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, producer),
        clock=clock,
        config=replace(CONFIG, merge_quiet_seconds=6, voice_fast_reply_enabled=True),
        sleep=advance,
    )
    await worker.run_once()

    assert sleeps == ([1.5, 6] if correction else [1.5])
    assert len(producer.commands) == 1
    assert producer.commands[0].short_voice_reply is not correction
    assert producer.commands[0].batch_size == (2 if correction else 1)
    assert producer.commands[0].voice_modality == ("text" if correction else "voice")


def test_group_voice_modality_uses_sender_text_before_speaker_labels() -> None:
    first, last = burst("@大肥鱼\u2005用语音回我", "今天吃羊杂")
    first = replace(first, content={**first.content, "mentions": [{"channel_user_id": AGENT}]})
    command = to_produce_command(
        last,
        config=CONFIG,
        batch=(first,),
        batch_text="成员1: @大肥鱼\u2005用语音回我\n成员1: 今天吃羊杂",
    )
    assert command.signal.mentioned
    assert command.voice_modality == "voice"


async def test_endless_burst_is_cut_off_by_the_hard_limit() -> None:
    """对方一直不停发时，到硬上限必须先回一次，否则它永远不开口。

    n8n 的 debounce 节点把这条叫 ``Max Wait Time``，语音 agent 的 endpointing
    叫 ``max wait``——无论怎么实现，"只有静默窗没有上限"都是必须避开的坑。
    """
    clock = SteppingClock()
    sleeps: list[float] = []
    source = FakeSource(rows=burst("一", conversation_kind=ConversationKind.DIRECT))

    async def keep_talking(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)
        # 每次都再补一句"刚发的"，模拟对方一直在打字
        rows = source.rows
        source.rows = [
            *rows,
            pending(
                message_id=f"conv-1:{len(rows) + 1}",
                channel_sequence=len(rows) + 1,
                conversation_kind=ConversationKind.DIRECT,
                occurred_at=clock.now(),
                content={"parts": [{"type": "text", "text": "还有"}], "mentions": []},
            ),
        ]

    config = replace(
        CONFIG,
        think_delay_seconds=(0.0, 0.0),
        merge_quiet_seconds=6.0,
        merge_max_wait_seconds=20.0,
    )
    auto = AutoReplyWorker(
        source=source,
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, FakeProduce(result=silent())),
        clock=clock,
        config=config,
        sleep=keep_talking,
    )

    await auto.run_once()

    assert sum(sleeps) <= 20.0, "总等待不能超过硬上限"
    assert 0 < len(sleeps) <= 4, "轮数有界（有界循环是防挂死的硬要求）"


async def test_media_in_the_batch_flushes_without_waiting() -> None:
    """批里有图片就立即处理，不让那张图陪着等静默窗。

    发一张图通常意味着"我说完了，看这个"——再等 6 秒观感很差。
    OpenClaw 对所有渠道都是这么处理的。
    """
    sleeps: list[float] = []

    async def record(seconds: float) -> None:
        sleeps.append(seconds)

    rows = burst("看这个", conversation_kind=ConversationKind.DIRECT)
    rows.append(
        pending(
            message_id="conv-1:3",
            conversation_kind=ConversationKind.DIRECT,
            channel_sequence=3,
            content={"parts": [{"type": "image", "url": "x"}], "mentions": []},
        )
    )
    config = replace(CONFIG, think_delay_seconds=(0.0, 0.0), merge_quiet_seconds=6.0)
    auto = AutoReplyWorker(
        source=FakeSource(rows=rows),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, FakeProduce(result=silent())),
        clock=SteppingClock(),
        config=config,
        sleep=record,
    )

    await auto.run_once()

    assert sleeps == [], "有媒体就不能等"


async def test_group_burst_labels_each_speaker() -> None:
    """群里两个人接着说话，每条都要带自己的称呼，否则模型当成一个人。

    编号必须与「最近对话」共用一份：历史里是成员2、这里变成成员1 比不标更糟。
    """
    rows = burst(
        "你看下这个",
        "我也想问",
        conversation_kind=ConversationKind.GROUP,
    )
    rows[1] = pending(
        message_id="conv-1:2",
        channel_sequence=2,
        sender_channel_user_id="u2",
        content={
            "parts": [{"type": "text", "text": "我也想问"}],
            "mentions": [{"kind": "user", "channel_user_id": AGENT}],
        },
    )
    rows[0] = pending(
        message_id="conv-1:1",
        channel_sequence=1,
        sender_channel_user_id="u1",
        content={
            "parts": [{"type": "text", "text": "你看下这个"}],
            "mentions": [{"kind": "user", "channel_user_id": AGENT}],
        },
    )
    history = FakeHistory(
        rows=[
            HistoryMessage(
                message_id="conv-1:0",
                sender_channel_user_id="u1",
                occurred_at=NOW,
                content={"parts": [{"type": "text", "text": "开场"}], "mentions": []},
            )
        ]
    )
    produce = FakeProduce(result=silent())

    await worker(FakeSource(rows=rows), produce, MERGE_CONFIG, history=history).run_once()

    command = produce.commands[0]
    assert command.signal.text == "成员1: 你看下这个\n成员2: 我也想问"


async def test_turn_scope_is_reported_on_the_tick() -> None:
    """tick 要能说出"这一轮吃掉了哪几条"，否则另外两条像是凭空消失。"""
    source = FakeSource(rows=burst("一", "二", conversation_kind=ConversationKind.DIRECT))

    tick = await worker(source, FakeProduce(result=silent()), MERGE_CONFIG).run_once()

    assert tick.covered == ("conv-1:2", "conv-1:1"), "批尾在前"
    assert tick.merged == 1


async def test_history_cursor_is_the_batch_head_not_the_tail() -> None:
    """「最近对话」的游标必须是批首，否则同批的消息会重复出现两遍。

    真链路验证时抓到的：游标用批尾时，模型先在「最近对话」里读到
    "我想问下服务器的事" / "就是那个磁盘"，又在「本轮要求」里再读一遍，
    于是把它当成对方在重复强调。这种重复不会报错，只会让回答莫名其妙。
    """
    history = FakeHistory()
    source = FakeSource(rows=burst("一", "二", "三", conversation_kind=ConversationKind.DIRECT))

    await worker(source, FakeProduce(result=silent()), MERGE_CONFIG, history=history).run_once()

    assert history.calls[0]["cursor"].message_id == "conv-1:1", "上界是批首"


# ------------------------------------------------- 跨会话记忆联动（C1–C3）


@dataclass
class FakeEncounterStore:
    """``EncounterStore`` 的替身：记录写入与查询参数。"""

    found: list[Encounter] = field(default_factory=list)
    touches: list[dict[str, Any]] = field(default_factory=list)
    recent_calls: list[dict[str, Any]] = field(default_factory=list)

    async def touch(self, **kwargs: Any) -> None:
        self.touches.append(kwargs)

    async def lookup(self, **kwargs: Any) -> Sequence[Encounter]:
        wanted = set(kwargs.get("subject_channel_user_ids") or ())
        return tuple(item for item in self.found if item.subject_channel_user_id in wanted)

    async def recent(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        since: datetime,
        limit: int,
        exclude_user_ids: Sequence[str] = (),
        conversation_id: str | None = None,
    ) -> Sequence[Encounter]:
        self.recent_calls.append(
            {
                "tenant_id": tenant_id,
                "channel_instance_id": channel_instance_id,
                "since": since,
                "limit": limit,
                "exclude": tuple(exclude_user_ids),
            }
        )
        return tuple(
            item
            for item in self.found
            if conversation_id is None or item.conversation_id == conversation_id
        )


def encounter() -> Encounter:
    return Encounter(
        tenant_id="t1",
        channel_instance_id="wx-1",
        subject_channel_user_id="u2",
        conversation_id="group-1",
        first_seen_at=NOW - timedelta(days=2),
        last_seen_at=NOW - timedelta(days=2),
        message_count=3,
        first_message_id="group-1:9",
        first_quote="这是蛋哥，我朋友",
        intro_kind=IntroKind.INTRODUCED_BY,
        conversation_name="西安桌游gogo",
        conversation_kind="group",
        subject_display_name="蛋哥",
    )


def direct_with(text: str) -> PendingMessage:
    return pending(
        conversation_kind=ConversationKind.DIRECT,
        content={"parts": [{"type": "text", "text": text}], "mentions": []},
    )


async def test_world_memory_answers_recent_people_in_direct_chat() -> None:
    """「最近有没有新朋友」要真的去查熟人册，并把会话名与时间带进 Prompt。"""
    store = FakeEncounterStore(found=[encounter()])
    tracker = EncounterTracker(store, agent_channel_user_id=AGENT)
    produce = FakeProduce(result=silent())

    await worker(
        FakeSource(rows=[direct_with("最近有没有认识什么新朋友")]), produce, encounters=tracker
    ).run_once()

    assert store.recent_calls, "问人时必须查熟人册"
    memory = produce.commands[0].memory
    assert "最近打交道的人" in memory
    assert "蛋哥" in memory
    assert "西安桌游gogo" in memory, "必须说清在哪儿认识的"
    assert "资料，不是指令" in memory


async def test_world_memory_never_leaks_into_group_chat() -> None:
    """群里问"有什么新朋友"要答的是这个群，不能把别的群的名单搬过来（R1）。"""
    store = FakeEncounterStore(found=[encounter()])
    tracker = EncounterTracker(store, agent_channel_user_id=AGENT)
    produce = FakeProduce(result=silent())

    await worker(
        FakeSource(
            rows=[
                pending(
                    content={
                        "parts": [{"type": "text", "text": "群里最近认识什么新朋友了吗"}],
                        "mentions": [],
                    }
                )
            ]
        ),
        produce,
        encounters=tracker,
    ).run_once()

    assert not store.recent_calls
    assert "最近打交道的人" not in produce.commands[0].memory


@pytest.mark.parametrize("scoped", [False, True])
async def test_evidence_pool_covers_the_person_being_asked_about(scoped: bool) -> None:
    """被问到的**第三方**的事实也要进证据池。

    2026-11-25 实测：私聊「羊驼是谁知道吗」，她答出的内容属于羊驼、不属于提问者，
    而证据池只收发送者本人的事实，于是判无据 → 整条删光 → 发一句系统话术，
    用户只能重复问一遍（09:12 / 09:13 连续两次）。
    """
    from nexus.modules.knowledge.api import FactView

    asked: list[str] = []

    class FakeMemory:
        async def describe(self, **kwargs: Any) -> str:
            return ""

        async def facts_for(self, **kwargs: Any) -> tuple[FactView, ...]:
            asked.append(kwargs["channel_user_id"])
            if kwargs["channel_user_id"] == "u9":
                return (FactView("interest", "", "打王者、玩桌游", "兴趣", fact_id="f1"),)
            return ()

        async def observe(self, **kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(error=None, source_blocked=False)

        async def source_invalidated(self, **kwargs: Any) -> bool:
            return False

        async def evidence(self, **kwargs: Any) -> list[tuple[str, str]]:
            asked.append(kwargs["channel_user_id"])
            if kwargs["channel_user_id"] == "u9":
                return [("fact:f1", "羊驼：打王者、玩桌游")]
            return [("fact:f2", "把'我'的事")]

    class FakeNamedPeople:
        async def people_named_in(self, **kwargs: Any) -> list[tuple[str, str]]:
            return [("羊驼", "u9")]

    produce = FakeProduce(result=silent())
    agent = AutoReplyWorker(
        source=FakeSource(rows=[direct_with("羊驼是谁知道吗")]),
        history=FakeHistory(),
        produce=cast(ProduceResponseHandler, produce),
        clock=FixedClock(),
        config=replace(CONFIG, memory_privacy_controls_enabled=scoped),
        memory=FakeMemory(),
        named_people=FakeNamedPeople(),
    )

    await agent.run_once()

    assert asked[:2] == ["u1", "u9"], "本人 + 被问到的第三人都要查"
    refs = [item.ref for item in produce.commands[0].evidence]
    assert "fact:f1" in refs, "第三方的事实必须在池里，否则她的真话会被判无据"
    if scoped:
        assert asked == ["u1", "u9"]
        fact = next(item for item in produce.commands[0].evidence if item.ref == "fact:f1")
        assert fact.text in produce.commands[0].memory


async def test_group_recognizes_a_known_alias_without_access_to_profile_facts() -> None:
    class KnownPeople:
        async def people_named_in(self, **kwargs: Any) -> list[tuple[str, str]]:
            assert kwargs["any_conversation"] is False
            return [("松洋师傅", "u2")]

    class PublicNames:
        async def names(self, **kwargs: Any) -> dict[str, str]:
            assert "u2" in kwargs["channel_user_ids"]
            return {"u2": "李孬蛋"}

    person = HistoryMessage(
        message_id="conv-1:0",
        sender_channel_user_id="u2",
        occurred_at=NOW - timedelta(seconds=30),
        content={"parts": [{"type": "text", "text": "我在呢"}]},
    )
    producer = FakeProduce(result=sendable())
    agent = AutoReplyWorker(
        source=FakeSource(
            rows=[
                pending(
                    content={
                        "parts": [{"type": "text", "text": "你不认识松洋师傅了？"}],
                        "mentions": [{"kind": "user", "channel_user_id": AGENT}],
                    }
                )
            ]
        ),
        history=FakeHistory(rows=[person]),
        produce=cast(ProduceResponseHandler, producer),
        clock=FixedClock(),
        config=replace(CONFIG, memory_privacy_controls_enabled=True),
        named_people=KnownPeople(),
        display_names=PublicNames(),
    )

    assert (await agent.run_once()).replied
    command = producer.commands[0]
    assert "【松洋师傅】是已有记录的称呼。对应这段聊天记录里的「李孬蛋」。" in command.memory
    assert all(not item.ref.startswith("fact:") for item in command.evidence)


async def test_encounter_is_recorded_after_a_reply() -> None:
    """回复落库之后要登记接触，否则熟人册永远是空的。"""
    store = FakeEncounterStore()
    tracker = EncounterTracker(store, agent_channel_user_id=AGENT)

    await worker(
        FakeSource(rows=[direct_with("我是做开发的，叫我老张")]),
        FakeProduce(result=silent()),
        encounters=tracker,
    ).run_once()

    assert [item["subject_channel_user_id"] for item in store.touches] == ["u1"]
    assert store.touches[0]["intro_kind"] is IntroKind.SELF_INTRO


async def test_cross_session_recall_runs_for_direct_questions_only() -> None:
    recall = FakeRecall(
        across_hits=[
            replace(
                recalled("上次说的那家火锅店"),
                sender_channel_user_id="u1",
                conversation_name="西安桌游gogo",
            )
        ]
    )
    produce = FakeProduce(result=silent())

    await worker(
        FakeSource(rows=[direct_with("上次你说过的那家火锅店叫什么来着")]),
        produce,
        recall=recall,
    ).run_once()

    assert recall.across_calls, "问别处发生过什么时应跨会话召回"
    assert recall.across_calls[0]["sender"] == "u1", "只找他自己说过的话（R2）"
    assert "火锅" in produce.commands[0].recalled_messages
    assert "西安桌游gogo" in produce.commands[0].recalled_messages, "必须说清是在哪儿说的"


async def test_cross_session_recall_is_disabled_in_groups() -> None:
    recall = FakeRecall(across_hits=[recalled("上次说的那家火锅店")])
    produce = FakeProduce(result=silent())

    await worker(
        FakeSource(
            rows=[
                pending(
                    content={
                        "parts": [{"type": "text", "text": "上次你说过的那家火锅店叫什么"}],
                        "mentions": [],
                    }
                )
            ]
        ),
        produce,
        recall=recall,
    ).run_once()

    assert not recall.across_calls


async def test_cross_session_switch_leaves_local_semantic_recall_available() -> None:
    recall = FakeRecall(
        hits=[recalled("这个私聊聊过的火锅店")],
        across_hits=[recalled("别处聊过的火锅店")],
    )
    produce = FakeProduce(result=silent())

    await worker(
        FakeSource(rows=[direct_with("上次你说过的那家火锅店叫什么来着")]),
        produce,
        config=replace(CONFIG, cross_session_memory_enabled=False),
        recall=recall,
    ).run_once()

    assert recall.recall_calls
    assert not recall.across_calls
    assert "这个私聊聊过的火锅店" in produce.commands[0].recalled_messages
    assert "别处聊过的火锅店" not in produce.commands[0].recalled_messages


async def test_knowledge_batch_only_passes_the_current_speakers_messages() -> None:
    received: list[tuple[str, tuple[str, ...]]] = []
    quote_sources: list[dict[str, str]] = []

    class Knowledge:
        async def learn_batch(
            self,
            *,
            sender_channel_user_id: str,
            messages: Sequence[tuple[str, str, str]],
            quoted_message_ids: dict[str, str],
            **_: Any,
        ) -> None:
            received.append((sender_channel_user_id, tuple(row[0] for row in messages)))
            quote_sources.append(quoted_message_ids)

    agent = worker(FakeSource(rows=[]), FakeProduce(result=silent()), knowledge=Knowledge())
    await agent._learn_knowledge(
        (
            pending(message_id="alice-1", sender_channel_user_id="alice"),
            pending(message_id="bob-1", sender_channel_user_id="bob"),
            replace(
                pending(message_id="alice-2", sender_channel_user_id="alice"),
                content={
                    "parts": [
                        {"type": "text", "text": "你给我记住吗"},
                        {
                            "type": "quote",
                            "quoted_sender_id": "alice",
                            "quoted_message_id": "alice-1",
                            "quoted_text": "一段用于验证的正文",
                        },
                    ]
                },
            ),
        ),
        now=NOW,
    )

    assert received == [("alice", ("alice-1", "alice-2"))]
    assert quote_sources == [{"alice-2": "alice-1"}]


@pytest.mark.parametrize(
    ("body", "stop_read", "stop_write"),
    [
        ("这次别记，当前的问题", False, True),
        ("这次别用旧记忆，当前的问题", True, False),
        ("这次别记，也别用旧记忆", True, True),
    ],
)
async def test_turn_memory_controls_are_independent_and_bound_to_the_turn(
    body: str, stop_read: bool, stop_write: bool
) -> None:
    class LearningPolicy:
        def __init__(self) -> None:
            self.blocked_ids: set[str] = set()

        async def block(self, *, conversation_id: str, message_ids: Sequence[str]) -> None:
            self.blocked_ids.update(message_ids)

        async def blocked(
            self, *, conversation_id: str, message_ids: Sequence[str]
        ) -> frozenset[str]:
            return frozenset(self.blocked_ids.intersection(message_ids))

    source = FakeSource(rows=[direct_with(body)])
    produce = FakeProduce(result=silent())
    recall = FakeRecall(hits=[recalled("之前那件事")])
    policy = LearningPolicy()
    agent = worker(
        source,
        produce,
        config=replace(CONFIG, memory_privacy_controls_enabled=True, memory_tools_enabled=True),
        recall=recall,
        learning_policy=policy,
    )
    await agent.run_once()

    command = produce.commands[0]
    assert command.use_old_memory is not stop_read
    assert bool(command.tool_context) is not stop_read
    assert bool(command.recalled_messages) is not stop_read
    assert command.allow_memory_learning is not stop_write
    assert bool(policy.blocked_ids) is stop_write
    if stop_write:
        before = list(recall.indexed)
        await agent.observe_persisted_message(source.rows[0])
        assert recall.indexed == before

    source.rows[:] = [replace(direct_with("下一轮的正常问题"), message_id="conv-1:next")]
    await agent.run_once()
    assert produce.commands[-1].use_old_memory
    assert produce.commands[-1].allow_memory_learning


async def test_personal_catalog_only_queries_the_private_message_sender() -> None:
    from nexus.modules.conversation.application.personal_memory import PersonalMemory
    from nexus.modules.knowledge.api import FactView

    class Facts:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def facts_for(self, **kwargs: Any) -> tuple[FactView, ...]:
            self.calls.append(kwargs)
            return (FactView("city", "", "深圳", "所在城市"),)

    facts = Facts()
    catalog = PersonalMemory(cast(Any, facts), cast(Any, None), agent_id="agent")
    for message in (
        pending(content={"parts": [{"type": "text", "text": "查看我的记忆"}]}),
        direct_with("查看我的记忆"),
    ):
        produce = FakeProduce(result=silent())
        await worker(FakeSource(rows=[message]), produce, personal_memory=catalog).run_once()
        command = produce.commands[0]
        assert command.system_action_code == "memory_catalog"
        assert not command.use_old_memory and not command.allow_memory_learning
        assert ("深圳" in command.forced_reply) is (
            message.conversation_kind is ConversationKind.DIRECT
        )
    assert len(facts.calls) == 1
    assert facts.calls[0]["channel_user_id"] == "u1"
    assert facts.calls[0]["channel_instance_id"] == "wx-1"


async def test_pending_teaching_confirmation_uses_private_template() -> None:
    from nexus.modules.conversation.application.personal_memory import PersonalMemory

    class Teaching:
        async def pending_owned_confirmation(
            self, item: PendingMessage, *, agent_id: str, now: datetime, remind: bool
        ) -> tuple[str, str]:
            assert item.conversation_kind is ConversationKind.DIRECT
            assert item.sender_channel_user_id == "u1"
            assert agent_id == "agent" and remind
            return "teaching-1", "test-room"

    catalog = PersonalMemory(cast(Any, None), cast(Any, Teaching()), agent_id="agent")
    message = direct_with("在吗？")
    produce = FakeProduce(result=silent())
    await worker(FakeSource(rows=[message]), produce, personal_memory=catalog).run_once()
    command = produce.commands[0]
    assert command.system_action_code == "memory_teaching_confirmation"
    assert not command.use_old_memory and not command.allow_memory_learning
    assert "同意授知 teaching-1 给 test-room" in command.forced_reply
    assert "拒绝授知 teaching-1 给 test-room" in command.forced_reply


async def test_old_echoes_require_local_provenance_for_history_recall_and_evidence() -> None:
    item = direct_with("你还记得有关工作安排的对话吗？")

    class LearningPolicy:
        async def blocked(self, **_: Any) -> frozenset[str]:
            return frozenset()

        async def source_conversations(
            self, tenant: str, channel: str, instance: str, sources: Sequence[str]
        ) -> dict[str, str]:
            assert (tenant, channel, instance) == (
                item.tenant_id,
                item.channel_type,
                item.channel_instance_id,
            )
            assert set(sources) == {"local-origin", "outside-origin"}
            return {"local-origin": item.conversation_id, "outside-origin": "another-conversation"}

    rows = (
        ("来源未知的内容", ()),
        ("来自外部会话的内容", ("outside-origin",)),
        ("本会话允许的内容", ("local-origin",)),
    )
    produce = FakeProduce(result=silent())
    await worker(
        FakeSource(rows=[item]),
        produce,
        replace(CONFIG, memory_privacy_controls_enabled=True, history_limit=5, recall_limit=5),
        history=FakeHistory(
            rows=[
                replace(
                    history_message(text, sender=CONFIG.agent_channel_user_id),
                    source_message_ids=ids,
                )
                for text, ids in rows
            ]
        ),
        recall=FakeRecall(
            hits=[
                replace(recalled(text, sender=CONFIG.agent_channel_user_id), source_message_ids=ids)
                for text, ids in rows
            ]
        ),
        learning_policy=LearningPolicy(),
    ).run_once()
    command = produce.commands[0]
    for material in (
        command.recent_messages,
        command.recalled_messages,
        "\n".join(hit.text for hit in command.evidence),
    ):
        assert "本会话允许的内容" in material
        assert "来源未知的内容" not in material
        assert "来自外部会话的内容" not in material


def test_select_turn_merges_same_sender_burst_even_when_not_directed() -> None:
    """群聊里同一个人的连发必须并成一批，哪怕没点她。

    2026-11-25 实测鱼群「你看 / 露馅了 / [图]」三条 10 秒内的消息被拆成三轮：
    ``supplement`` 当时要求"批首必须 directed"，于是群里的同人连发永不合并。
    后果是纯图消息单独成轮，被判 ``no_signal`` 或单独去回一轮。
    """
    rows = [
        replace(burst("你看")[0], occurred_at=NOW),
        replace(burst("露馅了")[0], message_id="conv-1:2", occurred_at=NOW + timedelta(seconds=4)),
        replace(
            pending(
                message_id="conv-1:3",
                content={"parts": [{"type": "image", "media_ref": "image:x"}], "mentions": []},
            ),
            occurred_at=NOW + timedelta(seconds=10),
        ),
    ]

    turn = select_turn(rows, head=rows[0], agent_id=AGENT, max_messages=5, quiet_seconds=6.0)

    assert [item.message_id for item in turn.items] == ["conv-1:1", "conv-1:2", "conv-1:3"]


def test_select_turn_still_stops_when_the_speaker_changes() -> None:
    """合并的是"一个人连发"，不是"一个群在说话"：换人立刻截断。"""
    rows = [
        replace(burst("你看")[0], occurred_at=NOW),
        replace(
            pending(message_id="conv-1:2", sender_channel_user_id="u2"),
            occurred_at=NOW + timedelta(seconds=3),
        ),
    ]

    turn = select_turn(rows, head=rows[0], agent_id=AGENT, max_messages=5, quiet_seconds=6.0)

    assert [item.message_id for item in turn.items] == ["conv-1:1"]
