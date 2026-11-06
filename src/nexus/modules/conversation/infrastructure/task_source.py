"""Conversation-scoped source: task state, not the legacy five-minute cutoff."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.ports import PendingMessage
from nexus.modules.conversation.domain.tasks import TaskLease, TaskLeaseLostError
from nexus.modules.conversation.domain.value_objects import ConversationKind
from nexus.modules.conversation.infrastructure.models import (
    ChatActionRow,
    ConversationRow,
    MessageRow,
)
from nexus.modules.conversation.infrastructure.task_models import ConversationTaskRow
from nexus.modules.conversation.infrastructure.task_queue import SqlTaskRepository
from nexus.shared.application.clock import Clock
from nexus.shared.domain.errors import InvalidValueError


class SqlClaimSource:
    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        lease: TaskLease,
        clock: Clock,
        *,
        snapshot_limit: int = 24,
    ) -> None:
        self._factory = factory
        self._lease = lease
        self._clock = clock
        self._snapshot_limit = snapshot_limit
        self._leases: tuple[TaskLease, ...] = (lease,)

    async def find_pending(
        self,
        *,
        since: datetime,
        exclude_sender: str | None,
        limit: int,
    ) -> Sequence[PendingMessage]:
        del since
        async with self._factory() as session:
            await SqlTaskRepository(session).fence(self._lease, now=self._clock.now())
            decided = exists().where(
                ChatActionRow.tenant_id == ConversationTaskRow.tenant_id,
                ChatActionRow.conversation_id == ConversationTaskRow.conversation_id,
                ChatActionRow.target_message_id == ConversationTaskRow.source_message_id,
            )
            statement = (
                select(MessageRow, ConversationRow)
                .join(
                    ConversationRow,
                    ConversationRow.conversation_id == MessageRow.conversation_id,
                )
                .join(
                    ConversationTaskRow,
                    ConversationTaskRow.source_message_id == MessageRow.message_id,
                )
                .where(
                    ConversationTaskRow.tenant_id == self._lease.task.tenant_id,
                    ConversationTaskRow.conversation_id == self._lease.task.conversation_id,
                    ConversationTaskRow.pool == self._lease.task.pool,
                    ConversationTaskRow.state.in_(("pending", "retry_wait", "leased")),
                )
                .order_by(
                    MessageRow.occurred_at,
                    func.coalesce(MessageRow.channel_sequence, -1),
                    MessageRow.message_id,
                )
                .limit(min(max(1, limit), self._snapshot_limit))
            )
            if self._lease.task.pool == "chat":
                statement = statement.where(~decided)
            else:
                statement = statement.where(
                    ConversationTaskRow.task_id == self._lease.task.task_id,
                    ConversationTaskRow.source_message_id == self._lease.task.source_message_id,
                )
            if exclude_sender:
                statement = statement.where(MessageRow.sender_channel_user_id != exclude_sender)
            rows = (await session.execute(statement)).all()
            return [
                PendingMessage(
                    message_id=message.message_id,
                    conversation_id=conversation.conversation_id,
                    tenant_id=conversation.tenant_id,
                    workspace_id=conversation.workspace_id,
                    channel_type=conversation.channel_type,
                    channel_instance_id=conversation.channel_instance_id,
                    conversation_kind=ConversationKind(conversation.kind),
                    sender_channel_user_id=message.sender_channel_user_id,
                    occurred_at=message.occurred_at,
                    content=message.content,
                    channel_sequence=message.channel_sequence,
                )
                for message, conversation in rows
            ]

    async def find_open_threads(self, *, since: datetime, limit: int) -> Sequence[PendingMessage]:
        return ()

    async def reserve(self, message_ids: tuple[str, ...]) -> tuple[TaskLease, ...]:
        requested = set(message_ids)
        if not requested:
            raise InvalidValueError("Task batch must not be empty")
        if requested == {item.task.source_message_id for item in self._leases}:
            async with self._factory() as session:
                for lease in self._leases:
                    await SqlTaskRepository(session).fence(lease, now=self._clock.now())
            return self._leases
        async with self._factory() as session, session.begin():
            rows = (
                await session.scalars(
                    select(ConversationTaskRow)
                    .where(
                        ConversationTaskRow.tenant_id == self._lease.task.tenant_id,
                        ConversationTaskRow.conversation_id == self._lease.task.conversation_id,
                        ConversationTaskRow.pool == "chat",
                        ConversationTaskRow.source_message_id.in_(requested),
                    )
                    .order_by(
                        ConversationTaskRow.occurred_at,
                        func.coalesce(ConversationTaskRow.channel_sequence, -1),
                        ConversationTaskRow.source_message_id,
                    )
                )
            ).all()
            ordered = tuple(row.source_message_id for row in rows)
            if len(ordered) != len(requested):
                raise TaskLeaseLostError("Batch source missing")
            self._leases = await SqlTaskRepository(session).reserve_batch(
                self._lease,
                ordered,
                now=self._clock.now(),
            )
            return self._leases

    async def begin_observation(self) -> None:
        return

    async def end_observation(self) -> None:
        return
