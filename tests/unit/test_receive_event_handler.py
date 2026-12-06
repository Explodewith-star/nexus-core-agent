"""ReceiveEventHandler 的单元测试。

用内存版 UnitOfWork 代替数据库，验证：
* 正常接收
* 重复投递（I1，存储层语义）
* 作用域不一致（I3）→ 返回 Err 且**无任何残留**
* 乱序接收（I2）→ 不推进序列号
* 非消息事件不产生消息行

Fake UoW 具备真实事务语义：未提交的退出会恢复到进入时的快照，
因此可以断言"失败后没有残留"。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from social_fake import FakeSocial

from nexus.modules.conversation.application.ports import (
    ConversationUnitOfWork,
    InboundEventRecord,
    OutboxMessage,
)
from nexus.modules.conversation.application.receive_event import (
    ReceiveEventCommand,
    ReceiveEventHandler,
    ReceiveEventResult,
)
from nexus.modules.conversation.domain.autonomy import AutonomyBudget
from nexus.modules.conversation.domain.conversation import Conversation, ReceiveOutcome
from nexus.modules.conversation.domain.mind import Mood, Relationship
from nexus.modules.conversation.domain.tasks import TaskSpec
from nexus.modules.conversation.domain.value_objects import (
    ConversationKind,
    ConversationScope,
    IncomingMessage,
)
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.shared.application.result import Err, Ok
from nexus.shared.domain.errors import ScopeMismatchError
from nexus.shared.infra.tracing import InMemoryTracer

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)

SCOPE = ConversationScope(
    tenant_id="t1",
    workspace_id="w1",
    channel_type="wechat_desktop",
    channel_instance_id="wx-1",
)

OTHER_SCOPE = ConversationScope(
    tenant_id="t1",
    workspace_id="w1",
    channel_type="wechat_desktop",
    channel_instance_id="wx-2",
)


class FakeClock:
    def now(self) -> datetime:
        return NOW


@dataclass
class FakeInboundEvents:
    rows: dict[tuple[str, str, str], InboundEventRecord] = field(default_factory=dict)

    async def add_if_absent(self, record: InboundEventRecord) -> bool:
        key = (record.tenant_id, record.channel_instance_id, record.idempotency_key)
        if key in self.rows:
            return False
        self.rows[key] = record
        return True


@dataclass
class FakeConversations:
    rows: dict[str, Conversation] = field(default_factory=dict)

    async def get(self, conversation_id: str) -> Conversation | None:
        return self.rows.get(conversation_id)

    async def save(self, conversation: Conversation) -> None:
        self.rows[conversation.id] = conversation


@dataclass
class FakeMessages:
    rows: list[tuple[str, IncomingMessage, Mapping[str, Any]]] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)

    async def add(
        self,
        conversation_id: str,
        message: IncomingMessage,
        content: Mapping[str, Any],
        *,
        memory_learning_blocked: bool = False,
        honor_group_learning: bool = False,
        group_learning_choice: bool | None = None,
    ) -> None:
        self.rows.append((conversation_id, message, content))
        if memory_learning_blocked:
            self.blocked.append(message.message_id)


@dataclass
class FakeOutbox:
    rows: list[OutboxMessage] = field(default_factory=list)

    async def add(self, message: OutboxMessage) -> None:
        self.rows.append(message)


@dataclass
class FakeTasks:
    rows: list[TaskSpec] = field(default_factory=list)

    async def register(self, task: TaskSpec) -> bool:
        if any(
            row.tenant_id == task.tenant_id
            and row.source_message_id == task.source_message_id
            and row.task_kind == task.task_kind
            for row in self.rows
        ):
            return False
        self.rows.append(task)
        return True


@dataclass
class FakeMind:
    """本测试不校验心智状态语义，只需满足 Port。"""

    mood: tuple[Mood, datetime] | None = None
    relationship: Relationship | None = None

    async def load_mood(self, agent_id: str) -> tuple[Mood, datetime] | None:
        return self.mood

    async def save_mood(self, agent_id: str, mood: Mood, *, now: datetime) -> None:
        self.mood = (mood, now)

    async def load_relationship(self, *, agent_id: str, channel_user_id: str) -> Any:
        return self.relationship

    async def save_relationship(
        self,
        *,
        agent_id: str,
        channel_user_id: str,
        relationship: Relationship,
        now: datetime,
    ) -> None:
        self.relationship = relationship


@dataclass
class FakeThoughts:
    rows: list[dict[str, Any]] = field(default_factory=list)

    async def record(self, **kwargs: Any) -> None:
        self.rows.append(kwargs)


@dataclass
class FakeReflections:
    rows: list[Any] = field(default_factory=list)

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
        return self.rows[:limit]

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
        return 0

    async def last_created_at(self, *, agent_id: str, subject_id: str) -> datetime | None:
        return None


@dataclass
class FakeStates:
    """本测试不校验 World State 语义，只需满足 Port。"""

    rows: dict[str, ConversationState] = field(default_factory=dict)

    async def load(self, conversation_id: str) -> ConversationState | None:
        return self.rows.get(conversation_id)

    async def save(self, conversation_id: str, state: ConversationState) -> None:
        from dataclasses import replace

        existing = self.rows.get(conversation_id, ConversationState())
        self.rows[conversation_id] = replace(state, group_paused_until=existing.group_paused_until)

    async def set_group_pause(self, conversation_id: str, until: datetime | None) -> None:
        from dataclasses import replace

        self.rows[conversation_id] = replace(
            self.rows.get(conversation_id, ConversationState()), group_paused_until=until
        )


@dataclass
class FakeBudgets:
    rows: dict[str, AutonomyBudget] = field(default_factory=dict)

    async def get(self, conversation_id: str) -> AutonomyBudget | None:
        return self.rows.get(conversation_id)

    async def save(self, conversation_id: str, tenant_id: str, budget: AutonomyBudget) -> None:
        self.rows[conversation_id] = budget


@dataclass
class FakeActions:
    rows: list[dict[str, object]] = field(default_factory=list)

    async def record(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        kind: str,
        occurred_at: datetime,
        target_message_id: str | None = None,
        reason_code: str | None = None,
        cost_micro_usd: int = 0,
    ) -> None:
        self.rows.append(
            {
                "tenant_id": tenant_id,
                "conversation_id": conversation_id,
                "kind": kind,
                "occurred_at": occurred_at,
                "target_message_id": target_message_id,
                "reason_code": reason_code,
                "cost_micro_usd": cost_micro_usd,
            }
        )


class FakeUnitOfWork:
    """具备快照回滚语义的事务替身。"""

    def __init__(self) -> None:
        self.inbound_events = FakeInboundEvents()
        self.conversations = FakeConversations()
        self.messages = FakeMessages()
        self.states = FakeStates()
        self.budgets = FakeBudgets()
        self.actions = FakeActions()
        self.outbox = FakeOutbox()
        self.tasks = FakeTasks()
        # 心智状态三件套：这条链路（收事件）根本不用它们，但**必须存在**。
        # 用 ``cast(ConversationUnitOfWork, fake)`` 绕过了类型检查，
        # 将来任何一处顺手访问到都会在运行时 ``AttributeError``——
        # 而那些访问往往在异常分支里，表现是"偶发 500"，极难复现。
        self.mind = FakeMind()
        self.thoughts = FakeThoughts()
        self.reflections = FakeReflections()
        self.social = FakeSocial()
        self.committed = False
        self.rolled_back = False
        self._snapshot: tuple[Any, ...] | None = None

    async def __aenter__(self) -> FakeUnitOfWork:
        self.committed = False
        self.rolled_back = False
        self._snapshot = (
            dict(self.inbound_events.rows),
            dict(self.conversations.rows),
            list(self.messages.rows),
            dict(self.states.rows),
            dict(self.budgets.rows),
            list(self.actions.rows),
            list(self.outbox.rows),
            list(self.social.confirmed),
            list(self.tasks.rows),
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self.committed:
            return
        (
            inbound,
            conversations,
            messages,
            states,
            budgets,
            actions,
            outbox,
            social_confirmed,
            tasks,
        ) = self._snapshot or ({}, {}, [], {}, {}, [], [], [], [])
        self.inbound_events.rows.clear()
        self.inbound_events.rows.update(inbound)
        self.conversations.rows.clear()
        self.conversations.rows.update(conversations)
        self.messages.rows = list(messages)
        self.states.rows.clear()
        self.states.rows.update(states)
        self.budgets.rows.clear()
        self.budgets.rows.update(budgets)
        self.actions.rows = list(actions)
        self.outbox.rows = list(outbox)
        self.social.confirmed = list(social_confirmed)
        self.tasks.rows = list(tasks)
        self.rolled_back = True

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


def make_command(
    *,
    idempotency_key: str = "idem-1",
    event_id: str = "evt-1",
    conversation_id: str = "conv-1",
    scope: ConversationScope = SCOPE,
    message_id: str = "m1",
    sequence: int | None = 10,
    with_message: bool = True,
    sender: str = "u1",
    content: Mapping[str, Any] | None = None,
    display_name: str | None = None,
) -> ReceiveEventCommand:
    record = InboundEventRecord(
        event_id=event_id,
        tenant_id=scope.tenant_id,
        workspace_id=scope.workspace_id,
        channel_type=scope.channel_type,
        channel_instance_id=scope.channel_instance_id,
        conversation_id=conversation_id,
        message_id=message_id if with_message else None,
        event_type="message.created",
        occurred_at=NOW,
        idempotency_key=idempotency_key,
        payload={"raw": "ignored"},
    )
    message = (
        IncomingMessage(
            message_id=message_id,
            sender_channel_user_id=sender,
            occurred_at=NOW,
            channel_sequence=sequence,
        )
        if with_message
        else None
    )
    return ReceiveEventCommand(
        record=record,
        scope=scope,
        conversation_kind=ConversationKind.GROUP,
        conversation_title="测试群",
        message=message,
        content=content or {"parts": [{"type": "text", "text": "hi"}]},
        sender_display_name=display_name,
    )


def make_handler(
    uow: FakeUnitOfWork,
    *,
    agent_channel_user_id: str = "",
    conversation_segments_enabled: bool = False,
    naming: Any = None,
    memory_privacy_controls_enabled: bool = False,
) -> ReceiveEventHandler:
    return ReceiveEventHandler(
        uow_factory=lambda: cast(ConversationUnitOfWork, uow),
        clock=FakeClock(),
        agent_channel_user_id=agent_channel_user_id,
        conversation_segments_enabled=conversation_segments_enabled,
        naming=naming,
        memory_privacy_controls_enabled=memory_privacy_controls_enabled,
    )


@dataclass
class FakeNaming:
    observations: list[Any] = field(default_factory=list)

    async def observe(self, observation: Any) -> None:
        self.observations.append(observation)


async def test_names_are_learned_when_the_message_is_stored() -> None:
    """认人跟着落库走：不看回复成败、不看模型调用。

    2026-11-23 的那条介绍（「这是萝莉，你可以叫他少萝 @茶云」）正好赶上
    生成失败，挂在回复之后的观察整条被跳过——第二天就不认识这个人。
    """
    uow = FakeUnitOfWork()
    naming = FakeNaming()
    handler = make_handler(uow, naming=naming)
    command = make_command(
        sender="wxid_owner",
        display_name="+",
        content={
            "parts": [{"type": "text", "text": "这是萝莉 你可以叫他少萝"}],
            "mentions": [{"kind": "user", "channel_user_id": "wxid_chayun"}],
        },
    )

    result = await handler.handle(command)

    assert isinstance(result, Ok)
    assert len(naming.observations) == 1
    observation = naming.observations[0]
    assert observation.message_id == "m1"
    assert observation.sender_channel_user_id == "wxid_owner"
    assert observation.display_name == "+"
    assert observation.text == "这是萝莉 你可以叫他少萝"
    assert observation.mention_channel_user_ids == ("wxid_chayun",)


async def test_own_messages_do_not_teach_names() -> None:
    """她自己说的话不是"别人怎么称呼自己"，否则会把她的口头禅记成别人的名字。"""
    uow = FakeUnitOfWork()
    naming = FakeNaming()
    handler = make_handler(uow, agent_channel_user_id="agent", naming=naming)

    await handler.handle(make_command(sender="agent", display_name="鲸鱼宝宝"))

    assert naming.observations == []


async def test_duplicate_event_does_not_relearn_names() -> None:
    uow = FakeUnitOfWork()
    naming = FakeNaming()
    handler = make_handler(uow, naming=naming)

    await handler.handle(make_command())
    result = await handler.handle(make_command())

    assert isinstance(result, Ok)
    assert result.value.duplicate is True
    assert len(naming.observations) == 1


@pytest.mark.parametrize(
    ("kind", "content", "expected"),
    (
        (
            ConversationKind.GROUP,
            {
                "mentions": [{"kind": "user", "channel_user_id": "agent"}],
                "parts": [{"type": "text", "text": "你看下这个问题"}],
            },
            True,
        ),
        (
            ConversationKind.GROUP,
            {
                "mentions": [],
                "parts": [
                    {"type": "quote", "quoted_sender_id": "agent", "quoted_text": "刚才的问题"},
                    {"type": "text", "text": "这个怎么处理"},
                ],
            },
            True,
        ),
        (
            ConversationKind.GROUP,
            {
                "mentions": [{"kind": "user", "channel_user_id": "other"}],
                "parts": [{"type": "text", "text": "帮忙看一下"}],
            },
            False,
        ),
        (
            ConversationKind.GROUP,
            {
                "mentions": [{"kind": "user", "channel_user_id": "agent"}],
                "parts": [{"type": "system", "event": "message.patted", "text": "有人拍了拍你"}],
            },
            False,
        ),
        (
            ConversationKind.GROUP,
            {
                "mentions": [{"kind": "user", "channel_user_id": "agent"}],
                "parts": [{"type": "text", "text": "你先潜水吧"}],
            },
            False,
        ),
        (
            ConversationKind.DIRECT,
            {
                "mentions": [],
                "parts": [{"type": "text", "text": "这个怎么处理"}],
            },
            False,
        ),
    ),
)
async def test_receive_tracks_only_explicit_group_question_obligations(
    kind: ConversationKind,
    content: Mapping[str, Any],
    expected: bool,
) -> None:
    uow = FakeUnitOfWork()
    handler = make_handler(uow, agent_channel_user_id="agent", conversation_segments_enabled=True)
    result = await handler.handle(replace(make_command(), conversation_kind=kind, content=content))

    assert isinstance(result, Ok)
    state = uow.states.rows.get("conv-1", ConversationState())
    if expected:
        assert [question.message_id for question in state.pending_questions] == ["m1"]
        assert state.pending_questions[0].text is None
    else:
        assert state.pending_questions == ()


async def test_conversation_segments_leave_question_tracking_off_by_default() -> None:
    uow = FakeUnitOfWork()
    handler = make_handler(uow, agent_channel_user_id="agent")
    command = replace(
        make_command(),
        content={
            "mentions": [{"kind": "user", "channel_user_id": "agent"}],
            "parts": [{"type": "text", "text": "你看下这个问题"}],
        },
    )

    assert isinstance(await handler.handle(command), Ok)
    assert uow.states.rows == {}


@pytest.mark.parametrize(
    ("kind", "body", "mention", "blocked"),
    [
        (ConversationKind.GROUP, "普通群消息", "other", True),
        (ConversationKind.GROUP, "普通群消息", "agent", False),
        (ConversationKind.DIRECT, "这次别记，今晚吃火锅", None, True),
        (ConversationKind.DIRECT, "这次别用旧记忆，今晚吃火锅", None, False),
    ],
)
async def test_receive_persists_learning_eligibility(
    kind: ConversationKind, body: str, mention: str | None, blocked: bool
) -> None:
    uow = FakeUnitOfWork()
    handler = make_handler(uow, agent_channel_user_id="agent", memory_privacy_controls_enabled=True)
    message = replace(
        make_command(),
        conversation_kind=kind,
        content={
            "parts": [{"type": "text", "text": body}],
            "mentions": [{"channel_user_id": mention}] if mention else [],
        },
    )
    assert isinstance(await handler.handle(message), Ok)
    assert bool(uow.messages.blocked) is blocked


async def test_receipt_trace_distinguishes_committed_receive_from_duplicate() -> None:
    uow = FakeUnitOfWork()
    tracer = InMemoryTracer()
    subject = ReceiveEventHandler(
        uow_factory=lambda: cast(ConversationUnitOfWork, uow),
        clock=FakeClock(),
        tracer=tracer,
    )
    first = await subject.handle(make_command())
    second = await subject.handle(make_command())
    assert isinstance(first, Ok) and isinstance(second, Ok)
    assert len(tracer.named("conversation.receive_commit")) == 1
    assert [span.attributes["duplicate"] for span in tracer.named("conversation.receive")] == [
        False,
        True,
    ]


async def test_only_agent_recapture_confirms_social_delivery_once() -> None:
    uow = FakeUnitOfWork()
    handler = ReceiveEventHandler(
        lambda: cast(ConversationUnitOfWork, uow),
        FakeClock(),
        social_enabled=True,
        agent_channel_user_id="agent",
    )
    first = make_command()
    result = await handler.handle(first)
    assert isinstance(result, Ok) and uow.social.confirmed == []
    own = make_command(
        idempotency_key="own-idem", event_id="own-evt", message_id="own-msg", sequence=11
    )
    assert own.message is not None
    own = replace(own, message=replace(own.message, sender_channel_user_id="agent"))
    result = await handler.handle(own)
    assert isinstance(result, Ok) and uow.social.confirmed == ["own-msg"]
    await handler.handle(own)
    assert uow.social.confirmed == ["own-msg"]


async def test_first_event_creates_conversation_and_outbox() -> None:
    uow = FakeUnitOfWork()

    result = await make_handler(uow).handle(make_command())

    assert isinstance(result, Ok)
    body: ReceiveEventResult = result.value
    assert body.duplicate is False
    assert body.outcome is ReceiveOutcome.ACCEPTED
    assert uow.committed is True
    assert len(uow.inbound_events.rows) == 1
    assert len(uow.messages.rows) == 1
    assert len(uow.outbox.rows) == 1
    assert uow.outbox.rows[0].event_type == "MessageReceived"
    conversation = uow.conversations.rows["conv-1"]
    assert conversation.message_count == 1
    assert conversation.last_sequence == 10


async def test_task_registration_is_transactional_and_excludes_agent_messages() -> None:
    uow = FakeUnitOfWork()
    handler = ReceiveEventHandler(
        uow_factory=lambda: cast(ConversationUnitOfWork, uow),
        clock=FakeClock(),
        tasks_enabled=True,
        task_quiet_seconds=6,
        task_deadline=timedelta(minutes=20),
        task_max_attempts=4,
        agent_channel_user_id="agent",
    )
    command = make_command()

    first = await handler.handle(command)
    duplicate = await handler.handle(command)

    assert isinstance(first, Ok) and isinstance(duplicate, Ok)
    assert duplicate.value.duplicate
    assert len(uow.tasks.rows) == 1
    task = uow.tasks.rows[0]
    assert command.message is not None
    assert task.source_message_id == command.message.message_id
    assert task.available_at == NOW + timedelta(seconds=6)
    assert task.deadline_at == NOW + timedelta(minutes=20)
    assert task.max_attempts == 4

    own = make_command(idempotency_key="own", event_id="own", message_id="own-message")
    assert own.message is not None
    own = replace(own, message=replace(own.message, sender_channel_user_id="agent"))
    await handler.handle(own)
    await handler.handle(make_command(idempotency_key="event-only", with_message=False))
    assert len(uow.tasks.rows) == 1


@pytest.mark.parametrize(
    ("kind", "mention", "body", "expected_priority", "expected_wait"),
    [
        (ConversationKind.GROUP, "agent", "@大肥鱼\u2005用语音回我：今天吃什么？", 10, 1.5),
        (ConversationKind.GROUP, "other", "@别人\u2005用语音回我：今天吃什么？", 0, 6),
        (ConversationKind.GROUP, "agent", "@大肥鱼\u2005用语音回我：算了，用文字回。", 0, 6),
        (ConversationKind.GROUP, "", "我真的不是肥鱼 用语音回我：吃什么？", 0, 6),
        (ConversationKind.DIRECT, "", "我真的不是肥鱼 用语音回我：吃什么？", 10, 1.5),
        (ConversationKind.DIRECT, "", "别人 用语音回我：吃什么？", 0, 6),
    ],
)
async def test_voice_request_gets_earlier_eligibility_only_if_explicitly_addressed(
    kind: ConversationKind, mention: str, body: str, expected_priority: int, expected_wait: float
) -> None:
    uow = FakeUnitOfWork()
    handler = ReceiveEventHandler(
        uow_factory=lambda: cast(ConversationUnitOfWork, uow),
        clock=FakeClock(),
        tasks_enabled=True,
        voice_fast_reply_enabled=True,
        agent_channel_user_id="agent",
        agent_display_name="我真的不是肥鱼",
    )
    command = make_command(
        scope=replace(SCOPE, channel_type="wechat_desktop"),
        content={
            "parts": [{"type": "text", "text": body}],
            "mentions": [{"channel_user_id": mention}] if mention else [],
        },
    )
    assert isinstance(await handler.handle(replace(command, conversation_kind=kind)), Ok)
    task = uow.tasks.rows[0]
    assert task.priority == expected_priority
    assert task.available_at == NOW + timedelta(seconds=expected_wait)


async def test_duplicate_event_has_no_side_effects() -> None:
    uow = FakeUnitOfWork()
    handler = make_handler(uow)
    await handler.handle(make_command())

    result = await handler.handle(make_command(event_id="evt-2", message_id="m2"))

    assert isinstance(result, Ok)
    assert result.value.duplicate is True
    assert len(uow.inbound_events.rows) == 1
    assert len(uow.messages.rows) == 1
    assert len(uow.outbox.rows) == 1


async def test_scope_mismatch_returns_error_and_leaves_no_trace() -> None:
    uow = FakeUnitOfWork()
    handler = make_handler(uow)
    await handler.handle(make_command())

    result = await handler.handle(
        make_command(idempotency_key="idem-2", event_id="evt-2", scope=OTHER_SCOPE)
    )

    assert isinstance(result, Err)
    assert isinstance(result.error, ScopeMismatchError)
    assert uow.committed is False
    assert len(uow.inbound_events.rows) == 1
    assert len(uow.messages.rows) == 1
    assert len(uow.outbox.rows) == 1
    assert uow.conversations.rows["conv-1"].message_count == 1


async def test_out_of_order_message_is_accepted_without_advancing_sequence() -> None:
    uow = FakeUnitOfWork()
    handler = make_handler(uow)
    await handler.handle(make_command())

    result = await handler.handle(
        make_command(idempotency_key="idem-2", event_id="evt-2", message_id="m-old", sequence=3)
    )

    assert isinstance(result, Ok)
    assert result.value.outcome is ReceiveOutcome.OUT_OF_ORDER
    conversation = uow.conversations.rows["conv-1"]
    assert conversation.last_sequence == 10
    assert conversation.message_count == 2


async def test_non_message_event_persists_only_the_inbound_event() -> None:
    uow = FakeUnitOfWork()

    result = await make_handler(uow).handle(make_command(with_message=False))

    assert isinstance(result, Ok)
    assert result.value.outcome is None
    assert len(uow.inbound_events.rows) == 1
    assert uow.messages.rows == []
    assert uow.outbox.rows == []
    assert uow.conversations.rows["conv-1"].message_count == 0
