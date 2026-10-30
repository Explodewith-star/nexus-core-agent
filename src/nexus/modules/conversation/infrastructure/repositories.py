"""conversation 模块的仓储实现（PostgreSQL）。

实现 application 层定义的 Protocol；领域层完全不知道 SQL 的存在。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from nexus.modules.conversation.application.ports import InboundEventRecord, OutboxMessage
from nexus.modules.conversation.domain.conversation import Conversation
from nexus.modules.conversation.domain.value_objects import (
    ConversationKind,
    ConversationScope,
    IncomingMessage,
)
from nexus.modules.conversation.infrastructure.models import (
    ConversationRow,
    InboundEventRow,
    MessageRow,
)
from nexus.shared.domain.errors import ConcurrencyConflictError
from nexus.shared.infra.outbox import OutboxRow


def _to_domain(row: ConversationRow) -> Conversation:
    return Conversation(
        row.conversation_id,
        scope=ConversationScope(
            tenant_id=row.tenant_id,
            workspace_id=row.workspace_id,
            channel_type=row.channel_type,
            channel_instance_id=row.channel_instance_id,
        ),
        kind=ConversationKind(row.kind),
        title=row.title,
        message_count=row.message_count,
        last_sequence=row.last_sequence,
        last_activity_at=row.last_activity_at,
        version=row.version,
    )


class SqlInboundEventRepository:
    """依靠唯一约束实现 I1（重复投递只入库一次）。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_if_absent(self, record: InboundEventRecord) -> bool:
        stmt = (
            pg_insert(InboundEventRow)
            .values(
                event_id=record.event_id,
                tenant_id=record.tenant_id,
                workspace_id=record.workspace_id,
                channel_type=record.channel_type,
                channel_instance_id=record.channel_instance_id,
                conversation_id=record.conversation_id,
                message_id=record.message_id,
                event_type=record.event_type,
                occurred_at=record.occurred_at,
                idempotency_key=record.idempotency_key,
                payload=dict(record.payload),
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "channel_instance_id", "idempotency_key"]
            )
            .returning(InboundEventRow.event_id)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none() is not None


class SqlConversationRepository:
    """乐观锁写入：``version`` 必须与库中一致，否则视为并发冲突。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, conversation_id: str) -> Conversation | None:
        row = await self._session.get(ConversationRow, conversation_id)
        return None if row is None else _to_domain(row)

    async def save(self, conversation: Conversation) -> None:
        existing = await self._session.get(ConversationRow, conversation.id)
        if existing is None:
            self._session.add(
                ConversationRow(
                    conversation_id=conversation.id,
                    tenant_id=conversation.scope.tenant_id,
                    workspace_id=conversation.scope.workspace_id,
                    channel_type=conversation.scope.channel_type,
                    channel_instance_id=conversation.scope.channel_instance_id,
                    kind=conversation.kind.value,
                    title=conversation.title,
                    message_count=conversation.message_count,
                    last_sequence=conversation.last_sequence,
                    last_activity_at=conversation.last_activity_at,
                    state={},
                    version=conversation.version,
                )
            )
            return

        stmt = (
            update(ConversationRow)
            .where(
                ConversationRow.conversation_id == conversation.id,
                ConversationRow.version == conversation.version,
            )
            .values(
                title=conversation.title,
                message_count=conversation.message_count,
                last_sequence=conversation.last_sequence,
                last_activity_at=conversation.last_activity_at,
                version=ConversationRow.version + 1,
            )
        )
        result = await self._session.execute(stmt)
        if getattr(result, "rowcount", 0) == 0:
            raise ConcurrencyConflictError("会话已被其他事务修改", conversation_id=conversation.id)


class SqlMessageRepository:
    """以 ``message_id`` 主键去重，避免同一条消息因不同幂等键被写两次。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(
        self,
        conversation_id: str,
        message: IncomingMessage,
        content: Mapping[str, Any],
    ) -> None:
        stmt = (
            pg_insert(MessageRow)
            .values(
                message_id=message.message_id,
                conversation_id=conversation_id,
                channel_sequence=message.channel_sequence,
                sender_channel_user_id=message.sender_channel_user_id,
                content=dict(content),
                occurred_at=message.occurred_at,
            )
            .on_conflict_do_nothing(index_elements=["message_id"])
        )
        await self._session.execute(stmt)


class SqlOutboxRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, message: OutboxMessage) -> None:
        self._session.add(
            OutboxRow(
                aggregate_type=message.aggregate_type,
                aggregate_id=message.aggregate_id,
                event_type=message.event_type,
                payload=dict(message.payload),
            )
        )
