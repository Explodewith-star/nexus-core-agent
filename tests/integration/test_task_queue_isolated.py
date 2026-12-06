"""Own PostgreSQL container and per-test schema; never reads .env or business DB."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import ExecWaitStrategy

from nexus.bootstrap.observability import ObservabilityService
from nexus.modules.conversation.application.ports import InboundEventRecord, PendingMessage
from nexus.modules.conversation.application.produce_response import (
    ProduceResponseCommand,
    ProduceResponseHandler,
)
from nexus.modules.conversation.application.prompt import StableBlocks
from nexus.modules.conversation.application.receive_event import (
    ReceiveEventCommand,
    ReceiveEventHandler,
)
from nexus.modules.conversation.application.reply import ReplyDraft
from nexus.modules.conversation.application.reply_pipeline import (
    ReplyOutcome,
    ReplyPipeline,
    ReplyPipelineCommand,
)
from nexus.modules.conversation.application.task_scheduler import (
    ClaimSource,
    EnhancementTaskWorker,
    PersistentTaskScheduler,
    TaskBoundProducer,
    TaskExecution,
)
from nexus.modules.conversation.domain.participation import (
    ParticipationDecision,
    ParticipationReason,
    ParticipationSignal,
)
from nexus.modules.conversation.domain.tasks import (
    TaskLease,
    TaskLeaseLostError,
    TaskSpec,
    TaskState,
)
from nexus.modules.conversation.domain.value_objects import (
    ConversationKind,
    ConversationScope,
    IncomingMessage,
)
from nexus.modules.conversation.infrastructure.models import (
    ChatActionRow,
    ConversationRow,
    MessageRow,
)
from nexus.modules.conversation.infrastructure.task_models import ConversationTaskRow, TaskLaneRow
from nexus.modules.conversation.infrastructure.task_queue import SqlTaskQueue, SqlTaskRepository
from nexus.modules.conversation.infrastructure.task_source import SqlClaimSource
from nexus.shared.application.llm import LlmUsage
from nexus.shared.application.result import Err, Ok, Result
from nexus.shared.domain.errors import DomainError, InvalidValueError, ScopeMismatchError
from nexus.shared.infra.db import Base
from nexus.shared.infra.outbox import OutboxRow

pytestmark = pytest.mark.integration
NOW = datetime(2026, 11, 3, tzinfo=UTC)
Factory = async_sessionmaker[AsyncSession]


@pytest.fixture(scope="module")
def task_database_url() -> Iterator[str]:
    container = (
        DockerContainer("pgvector/pgvector:pg17")
        .with_env("POSTGRES_USER", "task_test")
        .with_env("POSTGRES_PASSWORD", "isolated_test_only")
        .with_env("POSTGRES_DB", "task_test")
        .with_exposed_ports(5432)
        .waiting_for(ExecWaitStrategy(["pg_isready", "-h", "127.0.0.1"]))
    )
    with container:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(5432)
        yield f"postgresql+asyncpg://task_test:isolated_test_only@{host}:{port}/task_test"


@pytest.fixture
async def task_factory(
    task_database_url: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    schema = f"task_test_{uuid4().hex}"
    admin = create_async_engine(task_database_url)
    async with admin.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        task_database_url,
        connect_args={"server_settings": {"search_path": schema}},
    )
    tables = [
        Base.metadata.tables[name]
        for name in (
            "conversations",
            "messages",
            "chat_actions",
            "conversation_task_lanes",
            "conversation_tasks",
            "outbox",
            "inbound_events",
            "autonomy_budgets",
            "episode_source_blocks",
            "social_deliveries",
            "social_delivery_sources",
            "person_encounters",
            "person_summaries",
            "person_aliases",
        )
    ]
    try:
        async with engine.begin() as connection:
            await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def register(
    factory: async_sessionmaker[AsyncSession],
    message: str,
    *,
    conversation: str = "c1",
    tenant: str = "t1",
    sequence: int | None = 1,
    available: datetime = NOW,
    max_attempts: int = 3,
    priority: int = 0,
    pool: str = "chat",
    task_kind: str | None = None,
) -> TaskSpec:
    task = TaskSpec(
        task_id=f"task-{message}-{pool}",
        tenant_id=tenant,
        conversation_id=conversation,
        source_message_id=message,
        task_kind=task_kind or ("reply" if pool == "chat" else "extract"),
        occurred_at=NOW,
        channel_sequence=sequence,
        available_at=available,
        deadline_at=NOW + timedelta(hours=1),
        max_attempts=max_attempts,
        priority=priority,
        pool=pool,
    )
    async with factory() as session, session.begin():
        if await session.get(ConversationRow, conversation) is None:
            session.add(
                ConversationRow(
                    conversation_id=conversation,
                    tenant_id=tenant,
                    channel_type="test",
                    channel_instance_id="test",
                    kind="direct",
                )
            )
            await session.flush()
        if await session.get(MessageRow, message) is None:
            session.add(
                MessageRow(
                    message_id=message,
                    conversation_id=conversation,
                    channel_sequence=sequence,
                    sender_channel_user_id="user",
                    content={},
                    occurred_at=NOW,
                )
            )
        assert await SqlTaskRepository(session).register(task)
    return task


async def decide(
    factory: async_sessionmaker[AsyncSession],
    message: str,
    conversation: str = "c1",
) -> None:
    async with factory() as session, session.begin():
        session.add(
            ChatActionRow(
                tenant_id="t1",
                conversation_id=conversation,
                target_message_id=message,
                kind="no_reply",
                reason_code="no_signal",
                occurred_at=NOW,
            )
        )


async def test_transaction_registration_idempotency_scope_and_rollback(
    task_factory: Factory,
) -> None:
    task = await register(task_factory, "m1")
    async with task_factory() as session:
        assert not await SqlTaskRepository(session).register(task)
        await session.rollback()
    async with task_factory() as session, session.begin():
        with pytest.raises(ScopeMismatchError):
            await SqlTaskRepository(session).register(
                TaskSpec(
                    **{**task.__dict__, "task_id": "other", "tenant_id": "wrong"},
                )
            )
    async with task_factory() as session:
        session.add(
            MessageRow(
                message_id="rolled-back",
                conversation_id="c1",
                channel_sequence=2,
                sender_channel_user_id="user",
                content={},
                occurred_at=NOW,
            )
        )
        await SqlTaskRepository(session).register(
            TaskSpec(
                **{
                    **task.__dict__,
                    "task_id": "rollback",
                    "source_message_id": "rolled-back",
                    "channel_sequence": 2,
                },
            )
        )
        await session.rollback()
    async with task_factory() as session:
        assert await session.get(ConversationTaskRow, "rollback") is None
        assert await session.get(MessageRow, "rolled-back") is None


async def test_receive_event_persists_chat_task_in_the_message_transaction(
    task_factory: Factory,
) -> None:
    from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork

    handler = ReceiveEventHandler(
        uow_factory=lambda: SqlAlchemyUnitOfWork(task_factory),
        clock=TaskClock(),
        tasks_enabled=True,
        task_quiet_seconds=6,
        task_deadline=timedelta(minutes=20),
        task_max_attempts=4,
        agent_channel_user_id="agent",
    )
    command = ReceiveEventCommand(
        record=InboundEventRecord(
            event_id="event-m1",
            tenant_id="t1",
            workspace_id=None,
            channel_type="test",
            channel_instance_id="test",
            conversation_id="c1",
            message_id="m1",
            event_type="message.created",
            occurred_at=NOW,
            idempotency_key="event-m1",
            payload={},
        ),
        scope=ConversationScope(
            tenant_id="t1",
            workspace_id=None,
            channel_type="test",
            channel_instance_id="test",
        ),
        conversation_kind=ConversationKind.DIRECT,
        message=IncomingMessage(
            message_id="m1",
            sender_channel_user_id="user",
            occurred_at=NOW,
            channel_sequence=1,
        ),
        content={"parts": [{"type": "text", "text": "synthetic input"}]},
    )

    first = await handler.handle(command)
    duplicate = await handler.handle(command)

    assert isinstance(first, Ok) and isinstance(duplicate, Ok)
    assert duplicate.value.duplicate
    async with task_factory() as session:
        rows = (await session.scalars(select(ConversationTaskRow))).all()
    assert len(rows) == 1
    assert rows[0].source_message_id == "m1"
    assert rows[0].available_at == NOW + timedelta(seconds=6)
    assert rows[0].max_attempts == 4


async def test_concurrent_claims_serialize_conversation_and_order_triple(
    task_factory: Factory,
) -> None:
    await register(task_factory, "z", sequence=2)
    await register(task_factory, "b", sequence=1)
    await register(task_factory, "a", sequence=1)
    await register(task_factory, "other", conversation="c2")
    queue = SqlTaskQueue(task_factory)
    claims = await asyncio.gather(*(queue.claim(now=NOW) for _ in range(3)))
    leases = [claim for claim in claims if claim is not None]
    assert {lease.task.source_message_id for lease in leases} == {"a", "other"}
    assert await queue.claim(now=NOW) is None


async def test_due_head_blocks_later_message_without_blocking_other_conversation(
    task_factory: Factory,
) -> None:
    await register(task_factory, "first", available=NOW + timedelta(seconds=10), sequence=1)
    await register(task_factory, "later", sequence=2, priority=10)
    await register(task_factory, "ready", conversation="c2")
    queue = SqlTaskQueue(task_factory)
    lease = await queue.claim(now=NOW)
    assert lease and lease.task.source_message_id == "ready"
    assert await queue.claim(now=NOW) is None
    lease = await queue.claim(now=NOW + timedelta(seconds=10))
    assert lease and lease.task.source_message_id == "first"


async def test_voice_priority_is_bounded_by_wait_for_other_conversations(
    task_factory: Factory,
) -> None:
    await register(task_factory, "regular", conversation="a-regular")
    await register(
        task_factory, "aged", conversation="b-aged", available=NOW - timedelta(seconds=11)
    )
    await register(task_factory, "voice", conversation="z-voice", priority=10)
    queue = SqlTaskQueue(task_factory)
    first, second, third = [await queue.claim(now=NOW) for _ in range(3)]
    assert first and first.task.source_message_id == "aged"
    assert second and second.task.source_message_id == "voice"
    assert third and third.task.source_message_id == "regular"


async def test_fencing_reclaim_and_atomic_decision_rollback(task_factory: Factory) -> None:
    await register(task_factory, "m1")
    queue = SqlTaskQueue(task_factory)
    old = await queue.claim(now=NOW, lease_duration=timedelta(seconds=1))
    assert old
    current = await queue.claim(now=NOW + timedelta(seconds=2))
    assert current and current.token != old.token and current.attempt == 2
    async with task_factory() as session:
        repository = SqlTaskRepository(session)
        with pytest.raises(TaskLeaseLostError):
            await repository.fence(old, now=NOW + timedelta(seconds=2))
        await session.rollback()
    async with task_factory() as session:
        repository = SqlTaskRepository(session)
        await repository.fence(current, now=NOW + timedelta(seconds=2))
        session.add(
            OutboxRow(
                aggregate_type="conversation",
                aggregate_id="c1",
                event_type="response.ready",
                payload={"synthetic": True},
            )
        )
        session.add(
            ChatActionRow(
                tenant_id="t1",
                conversation_id="c1",
                target_message_id="m1",
                kind="no_reply",
                reason_code="no_signal",
                occurred_at=NOW,
            )
        )
        await repository.finish(current, now=NOW + timedelta(seconds=2))
        await session.rollback()
    async with task_factory() as session:
        assert await session.scalar(select(func.count()).select_from(ChatActionRow)) == 0
        assert await session.scalar(select(func.count()).select_from(OutboxRow)) == 0
    async with task_factory() as session, session.begin():
        repository = SqlTaskRepository(session)
        await repository.fence(current, now=NOW + timedelta(seconds=2))
        session.add(
            ChatActionRow(
                tenant_id="t1",
                conversation_id="c1",
                target_message_id="m1",
                kind="reply",
                reason_code="direct",
                occurred_at=NOW,
            )
        )
        session.add(
            OutboxRow(
                aggregate_type="conversation",
                aggregate_id="c1",
                event_type="response.ready",
                payload={"synthetic": True},
            )
        )
        await repository.finish(current, now=NOW + timedelta(seconds=2))
    async with task_factory() as session:
        assert await session.scalar(select(func.count()).select_from(ChatActionRow)) == 1
        assert await session.scalar(select(func.count()).select_from(OutboxRow)) == 1
    assert await queue.claim(now=NOW + timedelta(minutes=5)) is None


async def test_retry_exhaustion_and_deadline_have_decision_markers(task_factory: Factory) -> None:
    await register(task_factory, "m1", max_attempts=1)
    queue = SqlTaskQueue(task_factory)
    lease = await queue.claim(now=NOW)
    assert lease
    assert (
        await queue.retry(
            lease,
            now=NOW,
            error_code="llm_unavailable",
            retryable=True,
        )
        == TaskState.FAILED
    )
    # 生成失败也要观察（2026-11-23）：m1 补了一个 observe_message，
    # 它跑完之前同一个会话不领下一条 chat 任务（fail-closed 屏障）。
    observe = await queue.claim(now=NOW, pool="enhancement")
    assert observe and observe.task.task_kind == "observe_message"
    await queue.finish(observe, now=NOW)
    await register(task_factory, "m2", sequence=2)
    assert await queue.claim(now=NOW + timedelta(hours=2)) is None
    async with task_factory() as session:
        rows = (
            await session.scalars(
                select(ChatActionRow).order_by(ChatActionRow.target_message_id),
            )
        ).all()
        assert [row.reason_code for row in rows] == ["retry_exhausted", "task_expired"]


async def test_batch_reserves_prefix_and_requires_every_message_marker(
    task_factory: Factory,
) -> None:
    await register(task_factory, "m1", sequence=1)
    await register(task_factory, "m2", sequence=2)
    await register(task_factory, "m3", sequence=3)
    queue = SqlTaskQueue(task_factory)
    lease = await queue.claim(now=NOW)
    assert lease
    async with task_factory() as session:
        repository = SqlTaskRepository(session)
        with pytest.raises(InvalidValueError):
            await repository.reserve_batch(lease, ("m1", "m3"), now=NOW)
        await session.rollback()
    async with task_factory() as session, session.begin():
        leases = await SqlTaskRepository(session).reserve_batch(lease, ("m1", "m2"), now=NOW)
    assert len(leases) == 2 and leases[0].token == leases[1].token
    assert await queue.claim(now=NOW) is None
    async with task_factory() as session:
        with pytest.raises(InvalidValueError):
            await SqlTaskRepository(session).finish(leases[0], now=NOW)
        await session.rollback()
    await decide(task_factory, "m1")
    await decide(task_factory, "m2")
    async with task_factory() as session, session.begin():
        repository = SqlTaskRepository(session)
        for item in leases:
            await repository.finish(item, now=NOW)
    following = await queue.claim(now=NOW)
    assert following and following.task.source_message_id == "m3"


async def test_batch_member_waiting_out_its_quiet_window_still_joins(
    task_factory: Factory,
) -> None:
    """后到的那句还在自己的静默窗里，也必须能并进这一批。

    两个时钟不是同一个：任务可领时间是「**接收**时刻 + 静默窗」，
    而 worker 聚合用的是「**消息** `occurred_at` + 同一个静默窗」，
    两者差一个投递延迟。照 `available_at > now` 拒批，批首那条**已经生成好**
    的回复会跟着整批消失，且 `TaskLeaseLostError` 不可重试、成员各只耗
    10~15 秒（租约 90 秒）——2026-11-16 真机一天 12 条这样丢掉。
    """
    await register(task_factory, "m1", sequence=1)
    await register(task_factory, "m2", sequence=2, available=NOW + timedelta(seconds=3))
    queue = SqlTaskQueue(task_factory)
    lease = await queue.claim(now=NOW)
    assert lease is not None and lease.task.source_message_id == "m1"

    async with task_factory() as session, session.begin():
        leases = await SqlTaskRepository(session).reserve_batch(lease, ("m1", "m2"), now=NOW)

    assert [item.task.source_message_id for item in leases] == ["m1", "m2"]


async def test_restart_reconciles_decisions_before_regeneration(task_factory: Factory) -> None:
    await register(task_factory, "m1")
    await decide(task_factory, "m1")
    assert await SqlTaskQueue(task_factory).claim(now=NOW) is None
    async with task_factory() as session:
        row = await session.get(ConversationTaskRow, "task-m1-chat")
        assert row and row.state == TaskState.COMPLETED and row.attempt == 0


async def test_enhancement_pool_independent_and_retry_delay(task_factory: Factory) -> None:
    await register(task_factory, "m1")
    await register(task_factory, "m1", pool="enhancement")
    queue = SqlTaskQueue(task_factory)
    chat = await queue.claim(now=NOW)
    enhancement = await queue.claim(now=NOW, pool="enhancement")
    assert chat and enhancement
    assert (
        await queue.retry(
            enhancement,
            now=NOW,
            error_code="unavailable",
            retryable=True,
            retry_after=timedelta(seconds=30),
        )
        == TaskState.RETRY_WAIT
    )
    assert await queue.claim(now=NOW + timedelta(seconds=29), pool="enhancement") is None
    second = await queue.claim(now=NOW + timedelta(seconds=30), pool="enhancement")
    assert second and second.attempt == 2
    renewed = await queue.renew(
        second, now=NOW + timedelta(seconds=31), duration=timedelta(seconds=120)
    )
    assert renewed.lease_until == NOW + timedelta(seconds=151)
    async with task_factory() as session, session.begin():
        await SqlTaskRepository(session).finish(renewed, now=NOW + timedelta(seconds=32))


async def test_late_earlier_message_cannot_overlap_active_conversation(
    task_factory: Factory,
) -> None:
    await register(task_factory, "already-running", sequence=2)
    queue = SqlTaskQueue(task_factory)
    running = await queue.claim(now=NOW)
    assert running
    await register(task_factory, "late-arriving", sequence=1)
    assert await queue.claim(now=NOW) is None


async def test_locked_lane_is_skipped_without_waiting(task_factory: Factory) -> None:
    await register(task_factory, "locked")
    await register(task_factory, "free", conversation="c2")
    async with task_factory() as session, session.begin():
        await session.execute(
            select(TaskLaneRow)
            .where(
                TaskLaneRow.conversation_id == "c1",
            )
            .with_for_update()
        )
        lease = await asyncio.wait_for(SqlTaskQueue(task_factory).claim(now=NOW), timeout=2)
        assert lease and lease.task.source_message_id == "free"


async def test_bursty_conversation_does_not_starve_new_sessions(
    task_factory: Factory,
) -> None:
    for sequence in range(1, 41):
        await register(
            task_factory,
            f"flood-{sequence}",
            conversation="a-flood",
            sequence=sequence,
        )
    for index in range(9):
        await register(
            task_factory,
            f"low-{index}",
            conversation=f"low-{index}",
        )

    queue = SqlTaskQueue(task_factory)
    dispatched_at: dict[str, datetime] = {}
    for wave in range(5):
        now = NOW + timedelta(seconds=wave)
        leases = [
            await queue.claim(now=now, lease_duration=timedelta(seconds=30)) for _ in range(2)
        ]
        active = [lease for lease in leases if lease is not None]
        assert len(active) == 2
        for lease in active:
            if lease.task.conversation_id.startswith("low-"):
                dispatched_at[lease.task.conversation_id] = now
        for lease in active:
            await decide(
                task_factory,
                lease.task.source_message_id,
                lease.task.conversation_id,
            )
            await queue.finish(lease, now=now + timedelta(seconds=1))

    assert set(dispatched_at) == {f"low-{index}" for index in range(9)}
    assert max(dispatched_at.values()) - NOW <= timedelta(seconds=4)


async def test_real_scheduler_meets_low_frequency_wait_target_under_flood(
    task_factory: Factory,
) -> None:
    for sequence in range(1, 41):
        await register(
            task_factory,
            f"flood-real-{sequence}",
            conversation="a-flood",
            sequence=sequence,
        )
    for index in range(9):
        await register(
            task_factory,
            f"low-real-{index}",
            conversation=f"low-{index}",
        )

    clock = TaskClock()
    queue = SqlTaskQueue(task_factory)
    stop = asyncio.Event()
    low_finished = asyncio.Event()
    loop = asyncio.get_running_loop()
    eligible_at = loop.time()
    delays: dict[str, float] = {}
    finished: set[str] = set()
    active = 0
    peak = 0

    class FakeProviderWorker:
        def __init__(self, execution: TaskExecution) -> None:
            self.execution = execution

        async def run_once(self) -> object:
            nonlocal active, peak
            lease = self.execution.head
            conversation = lease.task.conversation_id
            if conversation.startswith("low-"):
                delays[conversation] = loop.time() - eligible_at
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(1)
                async with task_factory() as session, session.begin():
                    repository = SqlTaskRepository(session)
                    await repository.fence(lease, now=clock.now())
                    session.add(
                        ChatActionRow(
                            tenant_id=lease.task.tenant_id,
                            conversation_id=conversation,
                            target_message_id=lease.task.source_message_id,
                            kind="no_reply",
                            reason_code="no_signal",
                            occurred_at=clock.now(),
                        )
                    )
                    await repository.finish(lease, now=clock.now())
                self.execution.decided = True
                if conversation.startswith("low-"):
                    finished.add(conversation)
                    if len(finished) == 9:
                        low_finished.set()
            finally:
                active -= 1
            return None

    scheduler = PersistentTaskScheduler(
        queue=queue,
        clock=clock,
        source_factory=lambda lease: SqlClaimSource(task_factory, lease, clock),
        worker_factory=lambda _source, execution: FakeProviderWorker(execution),
        concurrency=2,
    )
    running = asyncio.create_task(scheduler.run_forever(stop=stop))
    try:
        await asyncio.wait_for(low_finished.wait(), timeout=20)
    finally:
        stop.set()
        await asyncio.wait_for(running, timeout=5)

    assert len(delays) == 9
    assert max(delays.values()) <= 5, f"Low-frequency wait exceeded 5s: {delays}"
    assert peak <= 2
    async with task_factory() as session:
        actions = await session.scalar(
            select(func.count())
            .select_from(ChatActionRow)
            .where(ChatActionRow.conversation_id.like("low-%"))
        )
        unfinished = await session.scalar(
            select(func.count())
            .select_from(ConversationTaskRow)
            .where(
                ConversationTaskRow.conversation_id.like("low-%"),
                ConversationTaskRow.state != TaskState.COMPLETED,
            )
        )
    assert actions == 9
    assert unfinished == 0


async def test_task_backlog_is_tenant_scoped_and_reports_watermark_blockers(
    task_factory: Factory,
) -> None:
    await register(task_factory, "chat-pending", conversation="c-chat")
    await register(
        task_factory,
        "observe-failed",
        conversation="c-observe-failed",
        max_attempts=1,
        pool="enhancement",
        task_kind="observe_message",
    )
    queue = SqlTaskQueue(task_factory)
    failed_lease = await queue.claim(now=NOW, pool="enhancement")
    assert failed_lease and failed_lease.task.source_message_id == "observe-failed"
    assert (
        await queue.retry(
            failed_lease,
            now=NOW,
            error_code="observer_failed",
            retryable=False,
        )
        == TaskState.FAILED
    )
    await register(
        task_factory,
        "observe-pending",
        conversation="c-observe",
        pool="enhancement",
        task_kind="observe_message",
    )
    await register(task_factory, "other-tenant", conversation="c-other", tenant="t2")

    backlog = await ObservabilityService(task_factory).task_backlog(tenant_id="t1")
    pools = backlog["pools"]
    assert pools["chat"]["pending"] == 1
    assert pools["chat"]["active"] == 1
    assert pools["enhancement"]["pending"] == 1
    assert pools["enhancement"]["failed"] == 1
    assert pools["enhancement"]["watermark_blocking"] == 2
    assert pools["enhancement"]["oldest_watermark_age_seconds"] >= 0

    other = await ObservabilityService(task_factory).task_backlog(tenant_id="t2")
    assert other["pools"]["chat"]["pending"] == 1
    assert other["pools"]["enhancement"]["active"] == 0


async def test_tenant_scoped_cancellation_fences_old_owner(task_factory: Factory) -> None:
    task = await register(task_factory, "m1")
    queue = SqlTaskQueue(task_factory)
    lease = await queue.claim(now=NOW)
    assert lease
    async with task_factory() as session, session.begin():
        repository = SqlTaskRepository(session)
        assert not await repository.cancel(task.task_id, tenant_id="other", now=NOW)
        assert await repository.cancel(task.task_id, tenant_id="t1", now=NOW)
        assert not await repository.cancel(task.task_id, tenant_id="t1", now=NOW)
    with pytest.raises(TaskLeaseLostError):
        await queue.renew(lease, now=NOW, duration=timedelta(seconds=30))
    async with task_factory() as session:
        assert await session.scalar(select(ChatActionRow.reason_code)) == "task_cancelled"


async def test_enhancement_deduplicates_each_input_version(task_factory: Factory) -> None:
    task = await register(task_factory, "m1", pool="enhancement")
    async with task_factory() as session, session.begin():
        repository = SqlTaskRepository(session)
        assert not await repository.register(task)
        updated = TaskSpec(
            **{
                **task.__dict__,
                "task_id": "version-two",
                "input_version": 2,
            }
        )
        assert await repository.register(updated)
        assert not await repository.register(updated)


@pytest.mark.parametrize(
    "assignment",
    [
        {"pool": "unbounded"},
        {"state": "unknown"},
        {"attempt": -1},
        {"attempt": 4},
        {"max_attempts": 0},
        {"input_version": -1},
        {"deadline_at": NOW},
        {"state": "leased"},
        {"lease_token": "orphan"},
        {"state": "completed"},
        {"terminal_reason": "orphan"},
    ],
)
async def test_task_database_checks_reject_invalid_states(
    task_factory: Factory,
    assignment: dict[str, object],
) -> None:
    await register(task_factory, "m1")
    async with task_factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(update(ConversationTaskRow).values(**assignment))
        await session.rollback()


async def test_chat_unique_key_cannot_be_bypassed_by_input_version(task_factory: Factory) -> None:
    task = await register(task_factory, "m1")
    async with task_factory() as session, session.begin():
        assert not await SqlTaskRepository(session).register(
            TaskSpec(
                **{
                    **task.__dict__,
                    "task_id": "different",
                    "input_version": 1,
                }
            )
        )


async def test_retry_after_deadline_is_terminal_not_permanently_pending(
    task_factory: Factory,
) -> None:
    await register(task_factory, "m1")
    queue = SqlTaskQueue(task_factory)
    lease = await queue.claim(now=NOW)
    assert lease
    assert (
        await queue.retry(
            lease,
            now=NOW,
            error_code="llm_unavailable",
            retryable=True,
            retry_after=timedelta(days=1),
        )
        == TaskState.EXPIRED
    )
    assert await queue.claim(now=NOW + timedelta(days=2)) is None


class TaskClock:
    def __init__(self, now: datetime = NOW) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


class SyntheticPipeline:
    def __init__(self, *, failure: DomainError | None = None) -> None:
        self.calls = 0
        self.commands: list[ReplyPipelineCommand] = []
        self.failure = failure
        self.entered: asyncio.Event | None = None
        self.resume: asyncio.Event | None = None

    async def run(self, command: ReplyPipelineCommand) -> Result[ReplyOutcome, DomainError]:
        self.calls += 1
        self.commands.append(command)
        if self.entered is not None:
            self.entered.set()
        if self.resume is not None:
            await self.resume.wait()
        if self.failure is not None:
            return Err(self.failure)
        return Ok(
            ReplyOutcome(
                decision=ParticipationDecision(
                    should_reply=True,
                    reason=ParticipationReason.DIRECT_MESSAGE,
                    message_id=command.message.message_id,
                    estimated_cost=1,
                    confidence=1,
                ),
                draft=ReplyDraft(
                    text="synthetic reply",
                    model="synthetic",
                    usage=LlmUsage(),
                    latency_ms=0,
                ),
                system_action=True,
            )
        )


def task_producer(
    factory: Factory,
    pipeline: SyntheticPipeline,
    *,
    clock: TaskClock | None = None,
) -> ProduceResponseHandler:
    from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork

    return ProduceResponseHandler(
        uow_factory=lambda: SqlAlchemyUnitOfWork(factory),
        clock=clock or TaskClock(),
        pipeline=cast(ReplyPipeline, pipeline),
    )


def task_command(*, task_leases: tuple[TaskLease, ...] = ()) -> ProduceResponseCommand:
    return ProduceResponseCommand(
        tenant_id="t1",
        conversation_id="c1",
        channel_type="test",
        channel_instance_id="test",
        message=IncomingMessage(
            message_id="m1",
            sender_channel_user_id="user",
            occurred_at=NOW,
        ),
        signal=ParticipationSignal(
            message_id="m1",
            occurred_at=NOW,
            text="synthetic",
            is_direct_message=True,
        ),
        stable=StableBlocks(rules="synthetic", persona="synthetic"),
        task_leases=task_leases,
    )


async def test_real_receive_registers_atomically_and_default_stays_disabled(
    task_factory: Factory,
) -> None:
    from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork

    scope = ConversationScope(
        tenant_id="t1",
        workspace_id=None,
        channel_type="test",
        channel_instance_id="test",
    )
    command = ReceiveEventCommand(
        record=InboundEventRecord(
            event_id="e1",
            tenant_id="t1",
            workspace_id=None,
            channel_type="test",
            channel_instance_id="test",
            conversation_id="c1",
            message_id="m1",
            event_type="message.created",
            occurred_at=NOW,
            idempotency_key="e1",
            payload={},
        ),
        scope=scope,
        conversation_kind=ConversationKind.DIRECT,
        message=IncomingMessage(
            message_id="m1",
            sender_channel_user_id="user",
            occurred_at=NOW,
            channel_sequence=1,
        ),
        content={"parts": [{"type": "text", "text": "synthetic"}]},
    )
    handler = ReceiveEventHandler(
        lambda: SqlAlchemyUnitOfWork(task_factory),
        TaskClock(),
        tasks_enabled=True,
        agent_channel_user_id="agent",
        task_quiet_seconds=6,
    )
    assert isinstance(await handler.handle(command), Ok)
    assert isinstance(await handler.handle(command), Ok)
    async with task_factory() as session:
        row = (await session.scalars(select(ConversationTaskRow))).one()
        assert row.available_at == NOW + timedelta(seconds=6)
    disabled = ReceiveEventHandler(lambda: SqlAlchemyUnitOfWork(task_factory), TaskClock())
    assert command.message is not None
    assert isinstance(
        await disabled.handle(
            replace(
                command,
                record=replace(
                    command.record, event_id="e2", idempotency_key="e2", message_id="m2"
                ),
                message=replace(command.message, message_id="m2", channel_sequence=2),
            )
        ),
        Ok,
    )
    async with task_factory() as session:
        assert await session.scalar(select(func.count()).select_from(ConversationTaskRow)) == 1


async def test_real_receive_persists_group_question_and_followup_resolves_it(
    task_factory: Factory,
) -> None:
    from nexus.modules.conversation.infrastructure.repositories import (
        SqlConversationStateRepository,
    )
    from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork

    scope = ConversationScope(
        tenant_id="t1",
        workspace_id=None,
        channel_type="test",
        channel_instance_id="test",
    )
    event = ReceiveEventCommand(
        record=InboundEventRecord(
            event_id="question-event",
            tenant_id="t1",
            workspace_id=None,
            channel_type="test",
            channel_instance_id="test",
            conversation_id="c1",
            message_id="question",
            event_type="message.created",
            occurred_at=NOW,
            idempotency_key="question-event",
            payload={},
        ),
        scope=scope,
        conversation_kind=ConversationKind.GROUP,
        message=IncomingMessage(
            message_id="question",
            sender_channel_user_id="user",
            occurred_at=NOW,
            channel_sequence=1,
        ),
        content={
            "mentions": [{"kind": "user", "channel_user_id": "agent"}],
            "parts": [{"type": "text", "text": "你看下这个问题"}],
        },
    )
    receiver = ReceiveEventHandler(
        lambda: SqlAlchemyUnitOfWork(task_factory),
        TaskClock(),
        agent_channel_user_id="agent",
        conversation_segments_enabled=True,
    )
    assert isinstance(await receiver.handle(event), Ok)

    pipeline = SyntheticPipeline()
    producer = task_producer(task_factory, pipeline)
    followup = task_command()
    followup = replace(
        followup,
        message=IncomingMessage(
            message_id="followup",
            sender_channel_user_id="user",
            occurred_at=NOW + timedelta(seconds=1),
        ),
        signal=ParticipationSignal(
            message_id="followup",
            occurred_at=NOW + timedelta(seconds=1),
            sender_id="user",
            text="接着刚才的问题说",
        ),
        conversation_segments_enabled=True,
    )
    result = await producer.handle(followup)

    assert isinstance(result, Ok)
    assert pipeline.commands[0].signal.addressed_to_agent
    async with task_factory() as session:
        state = await SqlConversationStateRepository(session).load("c1")
    assert state is not None
    assert state.pending_questions == ()


async def test_receive_invalid_task_rolls_back_event_message_and_outbox(
    task_factory: Factory,
) -> None:
    from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork

    scope = ConversationScope(
        tenant_id="t1",
        workspace_id=None,
        channel_type="test",
        channel_instance_id="test",
    )
    command = ReceiveEventCommand(
        record=InboundEventRecord(
            event_id="e1",
            tenant_id="t1",
            workspace_id=None,
            channel_type="test",
            channel_instance_id="test",
            conversation_id="c1",
            message_id="m1",
            event_type="message.created",
            occurred_at=NOW,
            idempotency_key="e1",
            payload={},
        ),
        scope=scope,
        conversation_kind=ConversationKind.DIRECT,
        message=IncomingMessage(message_id="m1", sender_channel_user_id="user", occurred_at=NOW),
    )
    handler = ReceiveEventHandler(
        lambda: SqlAlchemyUnitOfWork(task_factory),
        TaskClock(),
        tasks_enabled=True,
        agent_channel_user_id="agent",
        task_deadline=timedelta(seconds=1),
        task_quiet_seconds=6,
    )
    assert isinstance(await handler.handle(command), Err)
    async with task_factory() as session:
        for table in ("inbound_events", "messages", "outbox", "conversations"):
            assert (
                await session.scalar(
                    select(func.count()).select_from(
                        Base.metadata.tables[table],
                    )
                )
                == 0
            )


async def test_actual_producer_commits_task_audit_outbox_and_rejects_replay(
    task_factory: Factory,
) -> None:
    await register(task_factory, "m1")
    lease = await SqlTaskQueue(task_factory).claim(now=NOW)
    assert lease
    pipeline = SyntheticPipeline()
    producer = task_producer(task_factory, pipeline)
    command = task_command(task_leases=(lease,))
    result = await producer.handle(command)
    assert isinstance(result, Ok) and result.value.sendable
    async with task_factory() as session:
        row = await session.get(ConversationTaskRow, lease.task.task_id)
        assert row and row.state == TaskState.COMPLETED
        assert await session.scalar(select(func.count()).select_from(ChatActionRow)) == 1
        assert await session.scalar(select(func.count()).select_from(OutboxRow)) == 1
        enrichment = (
            await session.scalars(
                select(ConversationTaskRow).where(
                    ConversationTaskRow.pool == "enhancement",
                    ConversationTaskRow.source_message_id == "m1",
                )
            )
        ).one()
        assert enrichment.task_kind == "observe_turn"
        assert enrichment.state == TaskState.PENDING
    assert isinstance(await producer.handle(command), Err)
    assert pipeline.calls == 1

    queue = SqlTaskQueue(task_factory)
    assert await queue.claim(now=NOW, pool="chat") is None
    observed: list[str] = []
    attempts = 0

    async def observe(item: PendingMessage, include_reflection: bool) -> None:
        assert include_reflection
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("synthetic observer crash")
        observed.append(item.message_id)

    clock = TaskClock()
    scheduler = PersistentTaskScheduler(
        queue=queue,
        clock=clock,
        source_factory=lambda current: SqlClaimSource(task_factory, current, clock),
        worker_factory=lambda source, execution: EnhancementTaskWorker(
            source=source,
            execution=execution,
            observe=observe,
        ),
    )
    assert await scheduler.run_once()
    async with task_factory() as session:
        enrichment = (
            await session.scalars(
                select(ConversationTaskRow).where(
                    ConversationTaskRow.pool == "enhancement",
                )
            )
        ).one()
        assert enrichment.state == TaskState.RETRY_WAIT
        assert enrichment.attempt == 1
    clock._now += timedelta(seconds=3)
    assert await queue.claim(now=clock.now(), pool="chat") is None
    assert await scheduler.run_once()
    assert observed == ["m1"]
    async with task_factory() as session:
        enrichment = (
            await session.scalars(
                select(ConversationTaskRow).where(
                    ConversationTaskRow.pool == "enhancement",
                )
            )
        ).one()
        assert enrichment.state == TaskState.COMPLETED


async def test_actual_producer_rejects_stolen_lease_after_model_before_outbox(
    task_factory: Factory,
) -> None:
    await register(task_factory, "m1")
    queue = SqlTaskQueue(task_factory)
    lease = await queue.claim(now=NOW, lease_duration=timedelta(seconds=1))
    assert lease
    pipeline = SyntheticPipeline()
    pipeline.entered, pipeline.resume = asyncio.Event(), asyncio.Event()
    producer = task_producer(task_factory, pipeline)
    running = asyncio.create_task(producer.handle(task_command(task_leases=(lease,))))
    await pipeline.entered.wait()
    new = await asyncio.wait_for(queue.claim(now=NOW + timedelta(seconds=2)), timeout=2)
    assert new and new.token != lease.token
    pipeline.resume.set()
    assert isinstance(await running, Err)
    async with task_factory() as session:
        assert await session.scalar(select(func.count()).select_from(ChatActionRow)) == 0
        assert await session.scalar(select(func.count()).select_from(OutboxRow)) == 0


async def test_actual_producer_retryable_error_preserves_task_and_abandon_is_fenced(
    task_factory: Factory,
) -> None:
    await register(task_factory, "m1")
    queue = SqlTaskQueue(task_factory)
    lease = await queue.claim(now=NOW)
    assert lease
    pipeline = SyntheticPipeline(failure=DomainError(retryable=True))
    producer = task_producer(task_factory, pipeline)
    command = task_command(task_leases=(lease,))
    assert isinstance(await producer.handle(command), Err)
    async with task_factory() as session:
        row = await session.get(ConversationTaskRow, lease.task.task_id)
        assert row and row.state == TaskState.LEASED
        assert await session.scalar(select(func.count()).select_from(ChatActionRow)) == 0
    await producer.abandon(command, reason_code="generation_failed")
    async with task_factory() as session:
        row = await session.get(ConversationTaskRow, lease.task.task_id)
        assert row and row.state == TaskState.FAILED
        assert await session.scalar(select(func.count()).select_from(ChatActionRow)) == 1


async def test_real_auto_reply_scheduler_aggregates_old_tasks_without_since_cutoff(
    task_factory: Factory,
) -> None:
    from nexus.modules.conversation.application.auto_reply import AutoReplyConfig, AutoReplyWorker
    from nexus.modules.conversation.infrastructure.repositories import SqlConversationHistoryQuery

    await register(task_factory, "m1", sequence=1)
    await register(task_factory, "m2", sequence=2)
    pipeline = SyntheticPipeline()
    clock = TaskClock(NOW + timedelta(minutes=10))
    producer = task_producer(task_factory, pipeline, clock=clock)

    def worker(
        source: ClaimSource, execution: TaskExecution
    ) -> AutoReplyWorker | EnhancementTaskWorker:
        if execution.head.task.pool == "enhancement":

            async def observe(_item: PendingMessage, _include_reflection: bool) -> None:
                return

            return EnhancementTaskWorker(source, execution, observe)
        return AutoReplyWorker(
            source=source,
            history=SqlConversationHistoryQuery(task_factory),
            produce=TaskBoundProducer(producer, execution),
            clock=clock,
            config=AutoReplyConfig(
                agent_channel_user_id="agent",
                think_delay_seconds=(0, 0),
                merge_quiet_seconds=6,
                follow_up_enabled=False,
            ),
            defer_observations=True,
        )

    scheduler = PersistentTaskScheduler(
        queue=SqlTaskQueue(task_factory),
        clock=clock,
        source_factory=lambda lease: SqlClaimSource(task_factory, lease, clock),
        worker_factory=worker,
    )
    assert await scheduler.run_once()
    async with task_factory() as session:
        rows = (
            await session.scalars(
                select(ConversationTaskRow).where(ConversationTaskRow.pool == "chat"),
            )
        ).all()
        assert all(row.state == TaskState.COMPLETED for row in rows)
        assert await session.scalar(select(func.count()).select_from(ChatActionRow)) == 2
        assert await session.scalar(select(func.count()).select_from(OutboxRow)) == 1
    assert pipeline.calls == 1
    assert await scheduler.run_once()
    assert await scheduler.run_once()
    assert not await scheduler.run_once()
    async with task_factory() as session:
        enrichments = (
            await session.scalars(
                select(ConversationTaskRow).where(ConversationTaskRow.pool == "enhancement")
            )
        ).all()
        assert len(enrichments) == 2
        assert all(row.state == TaskState.COMPLETED for row in enrichments)


@pytest.mark.parametrize("change", ("leased", "not_due", "barrier"))
async def test_claim_rechecks_lane_after_waiting_for_task_lock(
    task_factory: Factory, change: str
) -> None:
    first = await register(task_factory, "race-1", conversation="c0")
    second = await register(task_factory, "race-2", conversation="c1")
    queue = SqlTaskQueue(task_factory)
    async with task_factory() as holder:
        row = await holder.scalar(
            select(ConversationTaskRow)
            .where(ConversationTaskRow.task_id == first.task_id)
            .with_for_update()
        )
        assert row is not None
        holder_pid = await holder.scalar(select(func.pg_backend_pid()))
        assert holder_pid is not None
        claiming = asyncio.create_task(queue.claim(now=NOW))
        try:
            async with task_factory() as probe:
                for _ in range(500):
                    blocked = await probe.scalar(
                        text(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                            "WHERE :pid=ANY(pg_blocking_pids(pid)))"
                        ),
                        {"pid": holder_pid},
                    )
                    if blocked:
                        break
                    await asyncio.sleep(0.01)
                else:
                    raise AssertionError("claim did not wait for the locked task")
            if change == "leased":
                row.state = TaskState.LEASED
                row.lease_until = NOW + timedelta(minutes=1)
                row.lease_token = "other-lease"
                row.attempt = 1
            elif change == "not_due":
                row.state = TaskState.RETRY_WAIT
                row.available_at = NOW + timedelta(minutes=1)
            else:
                await register(
                    task_factory,
                    "race-1",
                    conversation="c0",
                    pool="enhancement",
                    task_kind="observe_message",
                )
            await holder.commit()
            lease = await asyncio.wait_for(claiming, timeout=10)
        finally:
            if not claiming.done():
                claiming.cancel()
                await asyncio.gather(claiming, return_exceptions=True)

    assert lease is not None
    assert lease.task.task_id == second.task_id
    async with task_factory() as session:
        original = await session.get(ConversationTaskRow, first.task_id)
        assert original is not None
        if change == "leased":
            assert original.lease_token == "other-lease"
            assert original.attempt == 1
        else:
            assert original.state == (TaskState.RETRY_WAIT if change == "not_due" else "pending")


@pytest.mark.parametrize("count", (995, 1990))
async def test_load_tasks_are_fair_and_leave_one_audit_per_message(
    task_factory: Factory,
    count: int,
) -> None:
    async with task_factory() as session, session.begin():
        session.add_all(
            [
                ConversationRow(
                    conversation_id=f"c{number}",
                    tenant_id="t1",
                    channel_type="test",
                    channel_instance_id="test",
                    kind="group" if number == 0 else "direct",
                )
                for number in range(10)
            ]
        )
        await session.flush()
        messages = [
            MessageRow(
                message_id=f"load-{number:04d}",
                conversation_id=f"c{number if number < 10 else 0}",
                channel_sequence=number,
                sender_channel_user_id="user",
                content={"parts": [{"type": "text", "text": "synthetic input"}]},
                occurred_at=NOW,
            )
            for number in range(count)
        ]
        session.add_all(messages)
        await session.flush()
        repository = SqlTaskRepository(session)
        for message in messages:
            await repository.register(
                TaskSpec(
                    task_id=f"task-{message.message_id}",
                    tenant_id="t1",
                    conversation_id=message.conversation_id,
                    source_message_id=message.message_id,
                    task_kind="reply",
                    occurred_at=NOW,
                    channel_sequence=message.channel_sequence,
                    available_at=NOW,
                    deadline_at=NOW + timedelta(hours=1),
                )
            )
    queue = SqlTaskQueue(task_factory)
    claims = await asyncio.gather(*(queue.claim(now=NOW) for _ in range(10)))
    assert all(claim is not None for claim in claims)
    assert {claim.task.conversation_id for claim in claims if claim} == {
        f"c{number}" for number in range(10)
    }
    assert await queue.claim(now=NOW) is None
    async with task_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(
                    ConversationTaskRow,
                )
            )
            == count
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(
                    ConversationTaskRow,
                )
                .where(ConversationTaskRow.state == "leased")
            )
            == 10
        )

    async def finish_with_audit(lease: TaskLease) -> None:
        async with task_factory() as session, session.begin():
            repository = SqlTaskRepository(session)
            await repository.fence(lease, now=NOW)
            session.add(
                ChatActionRow(
                    tenant_id=lease.task.tenant_id,
                    conversation_id=lease.task.conversation_id,
                    target_message_id=lease.task.source_message_id,
                    kind="no_reply",
                    reason_code="no_signal",
                    occurred_at=NOW,
                )
            )
            await repository.finish(lease, now=NOW)

    for lease in claims:
        assert lease is not None
        await finish_with_audit(lease)
    for _ in range(count - len(claims)):
        lease = await queue.claim(now=NOW)
        assert lease is not None
        await finish_with_audit(lease)
    assert await queue.claim(now=NOW) is None

    async with task_factory() as session:
        task_counts = (
            await session.execute(
                select(
                    func.count(),
                    func.count(func.distinct(ConversationTaskRow.source_message_id)),
                ).select_from(ConversationTaskRow)
            )
        ).one()
        action_counts = (
            await session.execute(
                select(
                    func.count(),
                    func.count(func.distinct(ChatActionRow.target_message_id)),
                ).select_from(ChatActionRow)
            )
        ).one()
        unfinished = await session.scalar(
            select(func.count())
            .select_from(ConversationTaskRow)
            .where(ConversationTaskRow.state != TaskState.COMPLETED)
        )
    assert tuple(task_counts) == (count, count)
    assert tuple(action_counts) == (count, count)
    assert unfinished == 0


async def test_persisted_enhancement_watermark_blocks_chat_until_completed(
    task_factory: Factory,
) -> None:
    await register(task_factory, "m1")
    await register(task_factory, "m2", sequence=2)
    queue = SqlTaskQueue(task_factory)
    lease = await queue.claim(now=NOW)
    assert lease
    async with task_factory() as session, session.begin():
        session.add(
            ChatActionRow(
                tenant_id="t1",
                conversation_id="c1",
                kind="no_reply",
                target_message_id="m1",
                reason_code="no_signal",
                occurred_at=NOW,
            )
        )
        repository = SqlTaskRepository(session)
        assert await repository.register(
            TaskSpec(
                task_id="observe-m1",
                tenant_id="t1",
                conversation_id="c1",
                source_message_id="m1",
                task_kind="observe_message",
                pool="enhancement",
                input_version=1,
                occurred_at=lease.task.occurred_at,
                channel_sequence=lease.task.channel_sequence,
                available_at=NOW,
                deadline_at=NOW + timedelta(days=1),
                max_attempts=1,
            )
        )
        await repository.finish(lease, now=NOW)
    assert await queue.claim(now=NOW, pool="chat") is None
    enrichment = await queue.claim(now=NOW, pool="enhancement")
    assert enrichment
    assert (
        await queue.retry(
            enrichment,
            now=NOW,
            error_code="observer_failed",
            retryable=True,
        )
        == TaskState.FAILED
    )
    assert await queue.claim(now=NOW, pool="chat") is None
    assert await queue.retry_failed_enhancement(enrichment.task.task_id, now=NOW)
    retry = await queue.claim(now=NOW, pool="enhancement")
    assert retry
    clock = TaskClock(NOW)
    source = SqlClaimSource(task_factory, retry, clock)
    pending = await source.find_pending(since=NOW, exclude_sender=None, limit=1)
    assert [item.message_id for item in pending] == ["m1"]
    await queue.finish(retry, now=NOW)
    assert not await queue.retry_failed_enhancement(retry.task.task_id, now=NOW)
    following = await queue.claim(now=NOW)
    assert following and following.task.source_message_id == "m2"


async def test_failed_enhancement_is_recovered_once_then_stops_blocking(
    task_factory: Factory,
) -> None:
    """失败一次 → 自动再试一次；再失败 → 不再阻塞会话。

    真机（2026-11-23）：一条 `observe_turn` 重试耗尽后，西安桌游群 92 条消息
    堆在 pending，18:38 之后她一条都没决策——`failed` 是终态，没有任何恢复路径。
    """
    await register(task_factory, "m1")
    await register(task_factory, "m2", sequence=2)
    queue = SqlTaskQueue(task_factory)
    lease = await queue.claim(now=NOW)
    assert lease
    async with task_factory() as session, session.begin():
        session.add(
            ChatActionRow(
                tenant_id="t1",
                conversation_id="c1",
                kind="no_reply",
                target_message_id="m1",
                reason_code="no_signal",
                occurred_at=NOW,
            )
        )
        repository = SqlTaskRepository(session)
        assert await repository.register(
            TaskSpec(
                task_id="observe-m1",
                tenant_id="t1",
                conversation_id="c1",
                source_message_id="m1",
                task_kind="observe_message",
                pool="enhancement",
                input_version=1,
                occurred_at=lease.task.occurred_at,
                channel_sequence=lease.task.channel_sequence,
                available_at=NOW,
                deadline_at=NOW + timedelta(days=1),
                max_attempts=1,
            )
        )
        await repository.finish(lease, now=NOW)

    enrichment = await queue.claim(now=NOW, pool="enhancement")
    assert enrichment
    assert (
        await queue.retry(enrichment, now=NOW, error_code="observer_failed", retryable=True)
        == TaskState.FAILED
    )
    # 还没自动恢复过：fail-closed，先别放行
    assert await queue.claim(now=NOW, pool="chat") is None

    assert await queue.recover_blocked_enhancement(now=NOW) == 1
    # 恢复后在跑，仍不放行
    assert await queue.claim(now=NOW, pool="chat") is None
    recovered = await queue.claim(now=NOW, pool="enhancement")
    assert recovered and recovered.task.task_id == "observe-m1"
    assert (
        await queue.retry(recovered, now=NOW, error_code="observer_failed", retryable=True)
        == TaskState.FAILED
    )

    # 第二次失败：观察丢了，但会话必须继续运转
    following = await queue.claim(now=NOW, pool="chat")
    assert following and following.task.source_message_id == "m2"
    assert await queue.recover_blocked_enhancement(now=NOW) == 0


async def test_real_worker_batch_retry_is_bounded_and_exhaustion_marks_every_member(
    task_factory: Factory,
) -> None:
    from nexus.modules.conversation.application.auto_reply import AutoReplyConfig, AutoReplyWorker
    from nexus.modules.conversation.infrastructure.repositories import SqlConversationHistoryQuery

    await register(task_factory, "m1", sequence=1)
    await register(task_factory, "m2", sequence=2)
    clock = TaskClock(NOW + timedelta(minutes=10))
    pipeline = SyntheticPipeline(failure=DomainError(retryable=True))
    producer = task_producer(task_factory, pipeline, clock=clock)

    def worker(
        source: ClaimSource, execution: TaskExecution
    ) -> AutoReplyWorker | EnhancementTaskWorker:
        if execution.head.task.pool == "enhancement":

            async def observe(_item: PendingMessage, _include_reflection: bool) -> None:
                return

            return EnhancementTaskWorker(source, execution, observe)
        return AutoReplyWorker(
            source=source,
            history=SqlConversationHistoryQuery(task_factory),
            produce=TaskBoundProducer(producer, execution),
            clock=clock,
            config=AutoReplyConfig(
                agent_channel_user_id="agent",
                think_delay_seconds=(0, 0),
                merge_quiet_seconds=6,
                follow_up_enabled=False,
            ),
            defer_observations=True,
        )

    scheduler = PersistentTaskScheduler(
        queue=SqlTaskQueue(task_factory),
        clock=clock,
        source_factory=lambda lease: SqlClaimSource(task_factory, lease, clock),
        worker_factory=worker,
    )
    for advance in (0, 3, 5):
        clock._now += timedelta(seconds=advance)
        assert await scheduler.run_once()
    assert pipeline.calls == 3
    # 生成失败也要观察（2026-11-23）：两条消息各补一个 observe_message，
    # 它们跑完才算这一轮真的空。
    assert await scheduler.run_once()
    assert await scheduler.run_once()
    assert not await scheduler.run_once()
    async with task_factory() as session:
        tasks = (
            await session.scalars(
                select(ConversationTaskRow).where(ConversationTaskRow.pool == "chat"),
            )
        ).all()
        assert all(row.state == "failed" and row.attempt == 3 for row in tasks)
        actions = (await session.scalars(select(ChatActionRow))).all()
        assert {row.target_message_id for row in actions} == {"m1", "m2"}
        assert all(row.reason_code == "retry_exhausted" for row in actions)
        assert await session.scalar(select(func.count()).select_from(OutboxRow)) == 0


async def test_predecision_scheduler_crash_retries_without_creating_enrichment(
    task_factory: Factory,
) -> None:
    await register(task_factory, "m1")
    clock = TaskClock()

    class CrashingWorker:
        async def run_once(self) -> object:
            raise RuntimeError("synthetic predecision crash")

    scheduler = PersistentTaskScheduler(
        queue=SqlTaskQueue(task_factory),
        clock=clock,
        source_factory=lambda lease: SqlClaimSource(task_factory, lease, clock),
        worker_factory=lambda _source, _execution: CrashingWorker(),
    )

    assert await scheduler.run_once()
    async with task_factory() as session:
        task = await session.get(ConversationTaskRow, "task-m1-chat")
        assert task and task.state == TaskState.RETRY_WAIT
        assert task.last_error == "task_execution_failed"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ConversationTaskRow)
                .where(ConversationTaskRow.pool == "enhancement")
            )
            == 0
        )

    recovered = await SqlTaskQueue(task_factory).claim(now=NOW + timedelta(seconds=3))
    assert recovered and recovered.task.source_message_id == "m1"


async def test_scheduler_shutdown_reclaims_expired_lease_without_stale_commit(
    task_factory: Factory,
) -> None:
    await register(task_factory, "shutdown-message", conversation="shutdown")
    queue = SqlTaskQueue(task_factory)
    clock = TaskClock()
    stop = asyncio.Event()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class WaitingWorker:
        async def run_once(self) -> object:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            return None

    scheduler = PersistentTaskScheduler(
        queue=queue,
        clock=clock,
        source_factory=lambda lease: SqlClaimSource(task_factory, lease, clock),
        worker_factory=lambda _source, _execution: WaitingWorker(),
        concurrency=1,
        lease_duration=timedelta(seconds=5),
        heartbeat_seconds=1,
        idle_seconds=0.01,
    )
    running = asyncio.create_task(scheduler.run_forever(stop=stop))
    await asyncio.wait_for(started.wait(), timeout=2)
    stop.set()
    await asyncio.wait_for(running, timeout=2)
    assert cancelled.is_set()
    assert await queue.claim(now=NOW) is None

    reclaimed = await queue.claim(now=NOW + timedelta(seconds=6))
    assert reclaimed and reclaimed.attempt == 2
    stale = TaskLease(
        task=reclaimed.task,
        token="stale-token",
        attempt=1,
        lease_until=reclaimed.lease_until,
    )
    with pytest.raises(TaskLeaseLostError):
        async with task_factory() as session:
            await SqlTaskRepository(session).fence(stale, now=NOW + timedelta(seconds=6))


# ---------------------------------------------------------------- 跨会话记忆（C1）


class _Names:
    """``DisplayNames`` 的替身：只认显示名，不认识 identity 模块。"""

    def __init__(self, mapping: dict[str, str]) -> None:
        self._mapping = mapping

    async def names(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        channel_user_ids: Sequence[str],
    ) -> dict[str, str]:
        return {item: self._mapping[item] for item in channel_user_ids if item in self._mapping}


async def _conversation(
    factory: Factory, conversation_id: str, *, display_name: str, kind: str = "group"
) -> None:
    async with factory() as session, session.begin():
        session.add(
            ConversationRow(
                conversation_id=conversation_id,
                tenant_id="t1",
                channel_type="test",
                channel_instance_id="wx-1",
                kind=kind,
                title=conversation_id,
                display_name=display_name,
            )
        )


async def test_encounter_keeps_first_meeting_and_counts_later_ones(
    task_factory: Factory,
) -> None:
    """同一个人同一个会话只有一行：第一次见的时间与原话永久保留，之后只累加。"""
    from nexus.modules.conversation.domain.encounter import IntroKind
    from nexus.modules.conversation.infrastructure.encounters import (
        SqlPersonEncounterRepository,
    )

    await _conversation(task_factory, "group-1", display_name="西安桌游gogo")
    repo = SqlPersonEncounterRepository(task_factory, display_names=_Names({"u2": "蛋哥"}))

    await repo.touch(
        tenant_id="t1",
        channel_instance_id="wx-1",
        subject_channel_user_id="u2",
        conversation_id="group-1",
        message_id="m1",
        occurred_at=NOW,
        quote="这是蛋哥，我朋友",
        intro_kind=IntroKind.INTRODUCED_BY,
    )
    await repo.touch(
        tenant_id="t1",
        channel_instance_id="wx-1",
        subject_channel_user_id="u2",
        conversation_id="group-1",
        message_id="m2",
        occurred_at=NOW + timedelta(hours=2),
        quote="哈哈",
        intro_kind=IntroKind.APPEARED,
    )

    found = await repo.recent(
        tenant_id="t1", channel_instance_id="wx-1", since=NOW - timedelta(days=1), limit=10
    )
    assert len(found) == 1
    item = found[0]
    assert item.message_count == 2
    assert item.first_message_id == "m1", "第一次见的那条不能被他后来的话顶掉"
    assert item.first_seen_at == NOW
    assert item.last_seen_at == NOW + timedelta(hours=2)
    assert item.conversation_name == "西安桌游gogo", "没有群名就答不出在哪里认识的"
    assert item.subject_display_name == "蛋哥"


async def test_encounter_query_excludes_agent_and_orders_by_first_seen(
    task_factory: Factory,
) -> None:
    from nexus.modules.conversation.domain.encounter import IntroKind
    from nexus.modules.conversation.infrastructure.encounters import (
        SqlPersonEncounterRepository,
    )

    await _conversation(task_factory, "group-1", display_name="A 群")
    await _conversation(task_factory, "group-2", display_name="B 群")
    repo = SqlPersonEncounterRepository(task_factory)

    for user, conversation, at in (
        ("agent", "group-1", NOW),
        ("u2", "group-1", NOW - timedelta(days=3)),
        ("u3", "group-2", NOW - timedelta(hours=1)),
    ):
        await repo.touch(
            tenant_id="t1",
            channel_instance_id="wx-1",
            subject_channel_user_id=user,
            conversation_id=conversation,
            message_id=f"m-{user}",
            occurred_at=at,
            quote="hi",
            intro_kind=IntroKind.APPEARED,
        )

    found = await repo.recent(
        tenant_id="t1",
        channel_instance_id="wx-1",
        since=NOW - timedelta(days=7),
        limit=10,
        exclude_user_ids=("agent",),
    )

    assert [item.subject_channel_user_id for item in found] == ["u3", "u2"], "新的在前"
    assert all(item.conversation_name for item in found)

    scoped = await repo.recent(
        tenant_id="t1",
        channel_instance_id="wx-1",
        since=NOW - timedelta(days=7),
        limit=1,
        exclude_user_ids=("agent",),
        conversation_id="group-1",
    )
    assert [item.subject_channel_user_id for item in scoped] == ["u2"]


async def test_alias_scope_requires_a_source_in_the_current_conversation(
    task_factory: Factory,
) -> None:
    from nexus.modules.conversation.infrastructure.aliases import SqlPersonAliasRepository

    repo = SqlPersonAliasRepository(task_factory)
    await _conversation(task_factory, "group-1", display_name="A 群")
    await _conversation(task_factory, "group-2", display_name="B 群")
    for group, user, inputs in (
        ("group-1", "u1", ("小舟", "本群称呼")),
        ("group-2", "u2", ("小舟",)),
        ("group-2", "u1", ("外群称呼",)),
    ):
        message_id = f"{group}:{user}"
        async with task_factory.begin() as session:
            await session.execute(
                text(
                    "INSERT INTO messages (message_id, conversation_id, channel_sequence, "
                    "sender_channel_user_id, content, occurred_at) "
                    "VALUES (:m, :c, :seq, :u, '{}', :at)"
                ),
                {"m": message_id, "c": group, "seq": int(user[-1]), "u": user, "at": NOW},
            )
        await repo.bind(
            tenant_id="t1",
            channel_instance_id="wx-1",
            aliases=inputs,
            channel_user_id=user,
            source_message_id=message_id,
            at=NOW,
        )
    assert await repo.resolve(
        tenant_id="t1", channel_instance_id="wx-1", alias="小舟", conversation_id="group-1"
    ) == ("u1",)
    aliases = await repo.aliases_of(
        tenant_id="t1", channel_instance_id="wx-1", channel_user_id="u1", conversation_id="group-1"
    )
    assert {item.alias for item in aliases} == {"小舟", "本群称呼"}


@pytest.mark.parametrize("predicates", [("food_preference",), ()])
async def test_encounter_forget_respects_scope_and_clears_projection(
    task_factory: Factory, predicates: tuple[str, ...]
) -> None:
    from nexus.modules.conversation.domain.encounter import IntroKind
    from nexus.modules.conversation.infrastructure.encounters import (
        SqlPersonEncounterForgetter,
        SqlPersonEncounterRepository,
        SqlPersonSummaryRepository,
    )

    await _conversation(task_factory, "group-1", display_name="A 群")
    repo = SqlPersonEncounterRepository(task_factory)
    projection = SqlPersonSummaryRepository(task_factory)
    await repo.touch(
        tenant_id="t1",
        channel_instance_id="wx-1",
        subject_channel_user_id="u2",
        conversation_id="group-1",
        message_id="m1",
        occurred_at=NOW,
        quote="我是做开发的",
        intro_kind=IntroKind.SELF_INTRO,
    )

    async def lookup(tenant_id: str, identity_id: str) -> tuple[str, str, str] | None:
        return ("test", "wx-1", "u2") if identity_id == "identity-u2" else None

    await projection.refresh(
        tenant_id="t1", channel_instance_id="wx-1", subject_channel_user_id="u2", at=NOW
    )
    assert await projection.lookup(
        tenant_id="t1", channel_instance_id="wx-1", subject_channel_user_ids=("u2",)
    )

    forgetter = SqlPersonEncounterForgetter(task_factory, lookup)
    deleted = await forgetter.forget(
        tenant_id="t1", subject_identity_id="identity-u2", predicates=predicates
    )
    assert deleted == (0 if predicates else 1)
    for reader in (repo, projection):
        remaining = await reader.lookup(
            tenant_id="t1", channel_instance_id="wx-1", subject_channel_user_ids=("u2",)
        )
        assert bool(remaining) == bool(predicates)

    await projection.refresh(
        tenant_id="t1", channel_instance_id="wx-1", subject_channel_user_id="u2", at=NOW
    )
    rebuilt = await projection.lookup(
        tenant_id="t1", channel_instance_id="wx-1", subject_channel_user_ids=("u2",)
    )
    assert bool(rebuilt) == bool(predicates)
