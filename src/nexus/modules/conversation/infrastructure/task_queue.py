"""Short transaction claims and transaction-local decision fencing.

Call ``fence`` before writing decisions/outbox and ``finish`` afterwards in the
same UnitOfWork. No model or network call belongs inside that transaction.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import and_, exists, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.domain.tasks import (
    ENHANCEMENT_MAX_ATTEMPTS,
    TERMINAL_STATES,
    TaskLease,
    TaskLeaseLostError,
    TaskSpec,
    TaskState,
    retry_at,
)
from nexus.modules.conversation.infrastructure.models import (
    ChatActionRow,
    ConversationRow,
    MessageRow,
)
from nexus.modules.conversation.infrastructure.task_models import ConversationTaskRow, TaskLaneRow
from nexus.shared.domain.errors import InvalidValueError, ScopeMismatchError

_LOG = logging.getLogger(__name__)
_TERMINAL_REASONS = {
    "completed",
    "already_decided",
    "task_expired",
    "task_cancelled",
    "generation_failed",
    "retry_exhausted",
}


def _spec(row: ConversationTaskRow) -> TaskSpec:
    return TaskSpec(
        task_id=row.task_id,
        tenant_id=row.tenant_id,
        conversation_id=row.conversation_id,
        source_message_id=row.source_message_id,
        task_kind=row.task_kind,
        occurred_at=row.occurred_at,
        channel_sequence=row.channel_sequence,
        available_at=row.available_at,
        deadline_at=row.deadline_at,
        pool=row.pool,
        input_version=row.input_version,
        max_attempts=row.max_attempts,
        priority=row.priority,
    )


def _lease(row: ConversationTaskRow) -> TaskLease:
    if row.lease_token is None or row.lease_until is None:
        raise TaskLeaseLostError()
    return TaskLease(_spec(row), row.lease_token, row.attempt, row.lease_until)


class SqlTaskRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def register(self, task: TaskSpec) -> bool:
        await self._session.flush()
        owned = await self._session.scalar(
            select(MessageRow.message_id)
            .join(ConversationRow, MessageRow.conversation_id == ConversationRow.conversation_id)
            .where(
                MessageRow.message_id == task.source_message_id,
                ConversationRow.conversation_id == task.conversation_id,
                ConversationRow.tenant_id == task.tenant_id,
                MessageRow.occurred_at == task.occurred_at,
                MessageRow.channel_sequence.is_not_distinct_from(task.channel_sequence),
            )
        )
        if owned is None:
            raise ScopeMismatchError("Task must belong to its tenant, conversation and source")
        key = ["tenant_id", "source_message_id", "task_kind"]
        if task.pool == "enhancement":
            key.append("input_version")
        await self._session.execute(
            insert(TaskLaneRow)
            .values(
                tenant_id=task.tenant_id,
                conversation_id=task.conversation_id,
                pool=task.pool,
            )
            .on_conflict_do_nothing()
        )
        result = await self._session.scalar(
            insert(ConversationTaskRow)
            .values(
                task_id=task.task_id,
                tenant_id=task.tenant_id,
                conversation_id=task.conversation_id,
                source_message_id=task.source_message_id,
                task_kind=task.task_kind,
                pool=task.pool,
                input_version=task.input_version,
                occurred_at=task.occurred_at,
                channel_sequence=task.channel_sequence,
                available_at=task.available_at,
                deadline_at=task.deadline_at,
                max_attempts=task.max_attempts,
                priority=task.priority,
            )
            .on_conflict_do_nothing(
                index_elements=key,
                index_where=text(
                    "pool = 'chat'" if task.pool == "chat" else "pool = 'enhancement'",
                ),
            )
            .returning(ConversationTaskRow.task_id)
        )
        return result is not None

    async def _locked(self, lease: TaskLease, now: datetime) -> ConversationTaskRow:
        row = await self._session.scalar(
            select(ConversationTaskRow)
            .where(
                ConversationTaskRow.task_id == lease.task.task_id,
                ConversationTaskRow.tenant_id == lease.task.tenant_id,
                ConversationTaskRow.conversation_id == lease.task.conversation_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            row is None
            or row.state != TaskState.LEASED
            or row.lease_token != lease.token
            or row.lease_until is None
            or row.lease_until <= now
            or row.deadline_at <= now
        ):
            raise TaskLeaseLostError()
        return row

    async def fence(self, lease: TaskLease, *, now: datetime) -> None:
        row = await self._locked(lease, now)
        if row.pool == "chat" and await self._has_decision(row):
            raise TaskLeaseLostError("Task already has a committed decision")

    async def _has_decision(self, row: ConversationTaskRow) -> bool:
        return bool(
            await self._session.scalar(
                select(
                    exists().where(
                        ChatActionRow.tenant_id == row.tenant_id,
                        ChatActionRow.conversation_id == row.conversation_id,
                        ChatActionRow.target_message_id == row.source_message_id,
                    )
                )
            )
        )

    async def _lane_blocked(self, row: ConversationTaskRow, now: datetime) -> bool:
        running = (
            select(ConversationTaskRow.task_id)
            .where(
                ConversationTaskRow.tenant_id == row.tenant_id,
                ConversationTaskRow.conversation_id == row.conversation_id,
                ConversationTaskRow.pool == row.pool,
                ConversationTaskRow.state == TaskState.LEASED,
                ConversationTaskRow.lease_until > now,
                ConversationTaskRow.deadline_at > now,
            )
            .exists()
        )
        if row.pool != "chat":
            return bool(await self._session.scalar(select(running)))
        barrier = (
            select(ConversationTaskRow.task_id)
            .where(
                ConversationTaskRow.tenant_id == row.tenant_id,
                ConversationTaskRow.conversation_id == row.conversation_id,
                ConversationTaskRow.pool == "enhancement",
                ConversationTaskRow.task_kind.in_(
                    ("observe_message", "observe_turn", "sync_observation")
                ),
                # 只有"还在跑"的任务阻塞后续决策；失败过一次已被自动重排过的
                # 不再阻塞——否则一次瞬时失败就把这个会话永久冻住（2026-11-23：
                # 西安桌游群因此 92 条消息全部堆在 pending）。
                or_(
                    ConversationTaskRow.state.in_(
                        (TaskState.PENDING, TaskState.RETRY_WAIT, TaskState.LEASED)
                    ),
                    and_(
                        ConversationTaskRow.state.in_((TaskState.FAILED, TaskState.EXPIRED)),
                        ConversationTaskRow.auto_recovered_at.is_(None),
                    ),
                ),
            )
            .exists()
        )
        return bool(await self._session.scalar(select(running | barrier)))

    async def _terminal(
        self,
        row: ConversationTaskRow,
        now: datetime,
        state: TaskState,
        reason: str,
    ) -> None:
        if state not in TERMINAL_STATES or reason not in _TERMINAL_REASONS:
            raise InvalidValueError("Invalid task terminal state or reason")
        if row.pool == "chat" and not await self._has_decision(row):
            if state == TaskState.COMPLETED:
                raise InvalidValueError("Chat completion requires a transactional decision marker")
            self._session.add(
                ChatActionRow(
                    tenant_id=row.tenant_id,
                    conversation_id=row.conversation_id,
                    target_message_id=row.source_message_id,
                    kind="no_reply",
                    reason_code=reason,
                    occurred_at=now,
                )
            )
        row.state = state
        row.finished_at = now
        row.terminal_reason = reason
        row.lease_token = None
        row.lease_until = None
        if row.pool == "chat" and state in (TaskState.FAILED, TaskState.EXPIRED):
            # 生成失败 / 超时**不等于**这条消息没发生过。观察（抽取事实、认人、
            # 关系、相识时间线）与"回不回复"是两件事：今天那条介绍
            # 「这是萝莉，你可以叫他少萝」正好赶上生成失败，于是整条消息
            # 的记忆连同别名一起被跳过——用户看到的是"介绍过的人不认识"。
            await self._schedule_observation(row, now)
        if state in (TaskState.EXPIRED, TaskState.FAILED):
            _LOG.warning(
                "Persistent task terminated task=%s tenant=%s reason=%s attempt=%s",
                row.task_id,
                row.tenant_id,
                reason,
                row.attempt,
            )

    async def _schedule_observation(self, row: ConversationTaskRow, now: datetime) -> None:
        """给一条没能生成回复的消息补上观察任务（幂等）。"""
        await self._session.execute(
            insert(TaskLaneRow)
            .values(
                tenant_id=row.tenant_id,
                conversation_id=row.conversation_id,
                pool="enhancement",
            )
            .on_conflict_do_nothing()
        )
        await self._session.execute(
            insert(ConversationTaskRow)
            .values(
                task_id=str(uuid4()),
                tenant_id=row.tenant_id,
                conversation_id=row.conversation_id,
                source_message_id=row.source_message_id,
                task_kind="observe_message",
                pool="enhancement",
                input_version=1,
                occurred_at=row.occurred_at,
                channel_sequence=row.channel_sequence,
                available_at=now,
                deadline_at=max(row.deadline_at, now + timedelta(days=1)),
                max_attempts=ENHANCEMENT_MAX_ATTEMPTS,
                priority=row.priority,
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "source_message_id", "task_kind", "input_version"],
                index_where=text("pool = 'enhancement'"),
            )
        )

    async def finish(
        self,
        lease: TaskLease,
        *,
        now: datetime,
        state: TaskState = TaskState.COMPLETED,
        reason: str = "completed",
    ) -> None:
        row = await self._locked(lease, now)
        await self._session.flush()
        await self._terminal(row, now, state, reason)
        await self._session.flush()

    async def cancel(self, task_id: str, *, tenant_id: str, now: datetime) -> bool:
        row = await self._session.scalar(
            select(ConversationTaskRow)
            .where(
                ConversationTaskRow.task_id == task_id,
                ConversationTaskRow.tenant_id == tenant_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None or row.state in TERMINAL_STATES:
            return False
        await self._terminal(row, now, TaskState.CANCELLED, "task_cancelled")
        await self._session.flush()
        return True

    async def reserve_batch(
        self,
        lease: TaskLease,
        message_ids: tuple[str, ...],
        *,
        now: datetime,
    ) -> tuple[TaskLease, ...]:
        """Lease an exact ordered prefix selected by the existing W5 policy."""
        first = await self._locked(lease, now)
        if (
            not message_ids
            or message_ids[0] != first.source_message_id
            or len(set(message_ids)) != len(message_ids)
        ):
            raise InvalidValueError("Batch must begin with the claimed message")
        rows = list(
            (
                await self._session.scalars(
                    select(ConversationTaskRow)
                    .where(
                        ConversationTaskRow.tenant_id == first.tenant_id,
                        ConversationTaskRow.conversation_id == first.conversation_id,
                        ConversationTaskRow.pool == first.pool,
                        ConversationTaskRow.state.not_in(TERMINAL_STATES),
                    )
                    .order_by(
                        ConversationTaskRow.occurred_at,
                        func.coalesce(ConversationTaskRow.channel_sequence, -1),
                        ConversationTaskRow.source_message_id,
                        ConversationTaskRow.task_id,
                    )
                    .limit(len(message_ids))
                    .with_for_update()
                )
            ).all()
        )
        if tuple(row.source_message_id for row in rows) != message_ids:
            raise InvalidValueError("Batch cannot bypass an unfinished message")
        for row in rows:
            if row.task_id == first.task_id:
                continue
            # ``available_at`` 不参与判定：它只是 claim 的调度提示（**接收**时刻
            # + 静默窗），而 worker 聚合时用的是**消息自己**的时钟
            # （``occurred_at`` + 同一个静默窗）。两个时钟差一个投递延迟，
            # 于是批量里后到的那条常常"还没到点"，一旦据此拒批，
            # 整批（含已经生成好回复的批首）会被当 ``task_lease_lost``
            # 永久丢掉——2026-11-16 实测一天 12 条消息这样消失，用户看到的是
            # "它没回我"。真正的准入条件只有两项：还没被别人领走、还没过期。
            if (
                row.state not in (TaskState.PENDING, TaskState.RETRY_WAIT)
                or row.deadline_at <= now
                or row.attempt >= row.max_attempts
            ):
                raise TaskLeaseLostError("Batch member is not executable")
        for row in rows:
            if row.task_id != first.task_id:
                row.state = TaskState.LEASED
                row.lease_token = first.lease_token
                row.lease_until = min(first.lease_until or now, row.deadline_at)
                row.attempt += 1
        await self._session.flush()
        return tuple(_lease(row) for row in rows)


class SqlTaskQueue:
    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self._factory = factory

    async def claim(
        self,
        *,
        now: datetime,
        pool: str = "chat",
        lease_duration: timedelta = timedelta(seconds=90),
    ) -> TaskLease | None:
        if pool not in ("chat", "enhancement") or lease_duration <= timedelta():
            raise InvalidValueError("Invalid claim pool or duration")
        async with self._factory() as session, session.begin():
            repository = SqlTaskRepository(session)
            # The lane lock serializes claims, not generation. Its durable head
            # lease prevents another worker from crossing an in-flight turn.
            for _ in range(64):
                result = await session.execute(
                    text("""
                    SELECT head.task_id
                    FROM conversation_task_lanes AS lane
                    JOIN LATERAL (
                        SELECT t.task_id, t.available_at, t.deadline_at,
                               t.state, t.lease_until, t.priority
                        FROM conversation_tasks AS t
                        WHERE t.tenant_id = lane.tenant_id
                          AND t.conversation_id = lane.conversation_id AND t.pool = lane.pool
                          AND t.state IN ('pending','retry_wait','leased')
                        ORDER BY t.occurred_at, COALESCE(t.channel_sequence, -1),
                                 t.source_message_id, t.task_id
                        LIMIT 1
                    ) AS head ON TRUE
                    WHERE lane.pool = :pool
                      AND (
                        lane.pool <> 'chat' OR NOT EXISTS (
                          SELECT 1 FROM conversation_tasks AS barrier
                          WHERE barrier.tenant_id = lane.tenant_id
                            AND barrier.conversation_id = lane.conversation_id
                            AND barrier.pool = 'enhancement'
                            AND barrier.task_kind IN (
                                'observe_message','observe_turn','sync_observation'
                            )
                            AND (
                              barrier.state IN ('pending','retry_wait','leased')
                              OR (
                                barrier.state IN ('failed','expired')
                                AND barrier.auto_recovered_at IS NULL
                              )
                            )
                        )
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM conversation_tasks AS running
                          WHERE running.tenant_id = lane.tenant_id
                            AND running.conversation_id = lane.conversation_id
                            AND running.pool = lane.pool AND running.state = 'leased'
                            AND running.lease_until > :now AND running.deadline_at > :now
                      )
                      AND (head.deadline_at <= :now OR (
                          head.available_at <= :now AND
                          (head.state <> 'leased' OR head.lease_until <= :now)))
                    ORDER BY COALESCE(lane.last_claimed_at, head.available_at)
                               - LEAST(300, GREATEST(-300, head.priority))
                                 * INTERVAL '1 second',
                             (lane.last_claimed_at IS NOT NULL),
                             head.available_at, lane.conversation_id
                    LIMIT 1 FOR UPDATE OF lane SKIP LOCKED
                """),
                    {"pool": pool, "now": now},
                )
                task_id = result.scalar_one_or_none()
                if task_id is None:
                    return None
                row = await session.scalar(
                    select(ConversationTaskRow)
                    .where(
                        ConversationTaskRow.task_id == task_id,
                    )
                    .with_for_update()
                )
                if row is None:
                    continue
                if (
                    row.state not in (TaskState.PENDING, TaskState.RETRY_WAIT, TaskState.LEASED)
                    or row.available_at > now
                    or await repository._lane_blocked(row, now)
                ):
                    continue
                if row.pool == "chat" and await repository._has_decision(row):
                    await repository._terminal(
                        row,
                        now,
                        TaskState.COMPLETED,
                        "already_decided",
                    )
                elif row.deadline_at <= now:
                    await repository._terminal(row, now, TaskState.EXPIRED, "task_expired")
                elif row.attempt >= row.max_attempts:
                    await repository._terminal(row, now, TaskState.FAILED, "retry_exhausted")
                else:
                    row.state = TaskState.LEASED
                    row.attempt += 1
                    row.lease_token = str(uuid4())
                    row.lease_until = min(now + lease_duration, row.deadline_at)
                    lane = await session.get(
                        TaskLaneRow,
                        (row.tenant_id, row.conversation_id, row.pool),
                    )
                    if lane is None:
                        raise TaskLeaseLostError("Task lane disappeared")
                    lane.last_claimed_at = now
                    await session.flush()
                    return _lease(row)
                await session.flush()
        return None

    async def renew(
        self,
        lease: TaskLease,
        *,
        now: datetime,
        duration: timedelta,
    ) -> TaskLease:
        if duration <= timedelta():
            raise InvalidValueError("Lease duration must be positive")
        async with self._factory() as session, session.begin():
            row = await SqlTaskRepository(session)._locked(lease, now)
            row.lease_until = min(now + duration, row.deadline_at)
            await session.flush()
            return _lease(row)

    async def finish(
        self,
        lease: TaskLease,
        *,
        now: datetime,
        reason: str = "completed",
    ) -> None:
        async with self._factory() as session, session.begin():
            await SqlTaskRepository(session).finish(
                lease,
                now=now,
                state=TaskState.COMPLETED,
                reason=reason,
            )

    async def retry_failed_enhancement(self, task_id: str, *, now: datetime) -> bool:
        async with self._factory() as session, session.begin():
            row = await session.scalar(
                select(ConversationTaskRow)
                .where(
                    ConversationTaskRow.task_id == task_id,
                    ConversationTaskRow.pool == "enhancement",
                    ConversationTaskRow.task_kind.in_(
                        ("observe_message", "observe_turn", "sync_observation")
                    ),
                    ConversationTaskRow.state.in_((TaskState.FAILED, TaskState.EXPIRED)),
                )
                .with_for_update()
            )
            if row is None:
                return False
            row.state = TaskState.PENDING
            row.available_at = now
            row.deadline_at = now + timedelta(days=1)
            row.attempt = 0
            row.lease_until = None
            row.lease_token = None
            row.finished_at = None
            row.terminal_reason = None
            await session.flush()
            _LOG.warning(
                "Persistent enhancement task manually requeued task=%s",
                row.task_id,
            )
            return True

    async def recover_blocked_enhancement(self, *, now: datetime, limit: int = 3) -> int:
        """把「失败过、还没自动恢复过」的观察任务重排一次（有限次）。

        只在该会话**还有 chat backlog** 时做：没人等着被回复时，让它等人工处理
        更省一次模型调用。

        **为什么必须有它**：领取 chat 任务的 SQL 有一道 fail-closed 屏障，而
        ``failed`` 是终态、没有任何自动恢复路径。2026-11-23 实测：西安桌游群
        一条 ``observe_turn`` 重试耗尽后，该群 92 条消息全部堆在 pending，
        18:38 之后她一条都没决策，日志里只有一行 WARNING。

        ``auto_recovered_at`` 同时是"已经给过第二次机会"的标记：再失败就不再用
        它阻塞会话（见屏障条件）。
        """
        if limit <= 0:
            return 0
        async with self._factory() as session, session.begin():
            rows = (
                await session.execute(
                    text("""
                    UPDATE conversation_tasks AS t
                    SET state = 'pending',
                        available_at = :now,
                        deadline_at = GREATEST(t.deadline_at, :until),
                        attempt = 0,
                        lease_token = NULL,
                        lease_until = NULL,
                        finished_at = NULL,
                        terminal_reason = NULL,
                        auto_recovered_at = :now
                    WHERE t.task_id IN (
                        SELECT c.task_id
                        FROM conversation_tasks AS c
                        WHERE c.pool = 'enhancement'
                          AND c.task_kind IN (
                              'observe_message','observe_turn','sync_observation'
                          )
                          AND c.state IN ('failed','expired')
                          AND c.auto_recovered_at IS NULL
                          AND EXISTS (
                              SELECT 1 FROM conversation_tasks AS k
                              WHERE k.tenant_id = c.tenant_id
                                AND k.conversation_id = c.conversation_id
                                AND k.pool = 'chat'
                                AND k.state IN ('pending','retry_wait')
                          )
                        ORDER BY c.occurred_at
                        LIMIT :limit
                    )
                    RETURNING t.task_id
                    """),
                    {"now": now, "until": now + timedelta(days=1), "limit": limit},
                )
            ).all()
            if rows:
                _LOG.warning(
                    "Persistent enhancement tasks auto recovered count=%s ids=%s",
                    len(rows),
                    ",".join(str(row[0]) for row in rows),
                )
            return len(rows)

    async def retry(
        self,
        lease: TaskLease,
        *,
        now: datetime,
        error_code: str,
        retryable: bool,
        retry_after: timedelta = timedelta(),
        jitter: float = 0,
    ) -> TaskState:
        if re.fullmatch(r"[a-z][a-z0-9_]{0,99}", error_code) is None:
            raise InvalidValueError("Task errors must be bounded machine codes")
        async with self._factory() as session, session.begin():
            repository = SqlTaskRepository(session)
            row = await repository._locked(lease, now)
            # Store a bounded machine error, never provider text or message content.
            row.last_error = error_code
            due = retry_at(
                now=now,
                attempt=row.attempt,
                retry_after=retry_after,
                jitter=jitter,
            )
            if not retryable or row.attempt >= row.max_attempts:
                reason = "retry_exhausted" if retryable else "generation_failed"
                await repository._terminal(row, now, TaskState.FAILED, reason)
            elif due >= row.deadline_at:
                await repository._terminal(row, now, TaskState.EXPIRED, "task_expired")
            else:
                row.state = TaskState.RETRY_WAIT
                row.available_at = due
                row.lease_token = None
                row.lease_until = None
            await session.flush()
            return TaskState(row.state)
