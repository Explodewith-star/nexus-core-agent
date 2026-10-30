"""conversation 模块的仓储实现（PostgreSQL）。

实现 application 层定义的 Protocol；领域层完全不知道 SQL 的存在。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.ports import (
    InboundEventRecord,
    OutboxMessage,
    PendingMessage,
)
from nexus.modules.conversation.domain.autonomy import AutonomyBudget, AutonomyRules
from nexus.modules.conversation.domain.conversation import Conversation
from nexus.modules.conversation.domain.evidence import EvidenceKind, EvidenceRef
from nexus.modules.conversation.domain.value_objects import (
    ConversationKind,
    ConversationScope,
    IncomingMessage,
)
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.modules.conversation.infrastructure.models import (
    AutonomyBudgetRow,
    ChatActionRow,
    ConversationRow,
    InboundEventRow,
    MessageRow,
)
from nexus.shared.domain.errors import ConcurrencyConflictError, NotFoundError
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


class SqlPendingMessageQuery:
    """未决策消息的扫描。

    用一条 ``NOT EXISTS`` 反连接同时完成"取新消息"与"排除已决策"，
    而不是先查 chat_actions 再过滤：后者要把最近所有的 action 都取回 Python，
    消息一多就退化成两张大表的内存 join。

    只读，因此自己管理 session 生命周期——它被后台 worker 调用，
    不参与任何写事务。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def find_pending(
        self,
        *,
        since: datetime,
        exclude_sender: str | None,
        limit: int,
    ) -> Sequence[PendingMessage]:
        decided = (
            select(ChatActionRow.action_id)
            .where(
                ChatActionRow.target_message_id == MessageRow.message_id,
                ChatActionRow.conversation_id == MessageRow.conversation_id,
            )
            .exists()
        )
        stmt = (
            select(
                MessageRow.message_id,
                MessageRow.conversation_id,
                MessageRow.sender_channel_user_id,
                MessageRow.occurred_at,
                MessageRow.content,
                ConversationRow.tenant_id,
                ConversationRow.workspace_id,
                ConversationRow.channel_type,
                ConversationRow.channel_instance_id,
                ConversationRow.kind,
            )
            .join(ConversationRow, ConversationRow.conversation_id == MessageRow.conversation_id)
            .where(MessageRow.occurred_at >= since)
            .where(~decided)
            .order_by(MessageRow.occurred_at, MessageRow.message_id)
            .limit(limit)
        )
        if exclude_sender:
            stmt = stmt.where(MessageRow.sender_channel_user_id != exclude_sender)

        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()

        return [
            PendingMessage(
                message_id=row.message_id,
                conversation_id=row.conversation_id,
                tenant_id=row.tenant_id,
                workspace_id=row.workspace_id,
                channel_type=row.channel_type,
                channel_instance_id=row.channel_instance_id,
                conversation_kind=ConversationKind(row.kind),
                sender_channel_user_id=row.sender_channel_user_id,
                occurred_at=row.occurred_at,
                content=row.content or {},
            )
            for row in rows
        ]


class SqlConversationStateRepository:
    """World State 快照，存在 ``conversations.state`` 这个 JSONB 列上。

    只改 ``state``，不碰 ``version``：乐观锁属于会话聚合根的写入路径，
    两条路径若都自增 version 会互相打断。
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load(self, conversation_id: str) -> ConversationState | None:
        row = await self._session.get(ConversationRow, conversation_id)
        if row is None:
            return None
        return ConversationState.from_dict(row.state or {})

    async def save(self, conversation_id: str, state: ConversationState) -> None:
        stmt = (
            update(ConversationRow)
            .where(ConversationRow.conversation_id == conversation_id)
            .values(state=state.to_dict())
        )
        result = await self._session.execute(stmt)
        if getattr(result, "rowcount", 0) == 0:
            raise NotFoundError("会话不存在，无法保存 World State", conversation_id=conversation_id)


class SqlAutonomyBudgetRepository:
    """自治预算快照。规则参数随行存储，便于回溯"当时用的是哪套配置"。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, conversation_id: str) -> AutonomyBudget | None:
        row = await self._session.get(AutonomyBudgetRow, conversation_id)
        if row is None:
            return None
        return AutonomyBudget(
            energy=row.energy,
            last_refill_at=row.last_refill_at,
            rules=AutonomyRules(
                max_energy=row.max_energy,
                regen_per_minute=row.regen_per_minute,
                busy_threshold=row.busy_threshold,
            ),
        )

    async def save(self, conversation_id: str, tenant_id: str, budget: AutonomyBudget) -> None:
        stmt = (
            pg_insert(AutonomyBudgetRow)
            .values(
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                energy=budget.energy,
                last_refill_at=budget.last_refill_at,
                max_energy=budget.rules.max_energy,
                regen_per_minute=budget.rules.regen_per_minute,
                busy_threshold=budget.rules.busy_threshold,
                version=0,
            )
            .on_conflict_do_update(
                index_elements=["conversation_id"],
                set_={
                    "energy": budget.energy,
                    "last_refill_at": budget.last_refill_at,
                    "max_energy": budget.rules.max_energy,
                    "regen_per_minute": budget.rules.regen_per_minute,
                    "busy_threshold": budget.rules.busy_threshold,
                    "version": AutonomyBudgetRow.version + 1,
                },
            )
        )
        await self._session.execute(stmt)


class SqlChatActionRepository:
    """只追加的行为审计流。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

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
        self._session.add(
            ChatActionRow(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                kind=kind,
                target_message_id=target_message_id,
                reason_code=reason_code,
                cost_micro_usd=cost_micro_usd,
                occurred_at=occurred_at,
            )
        )


class SqlEvidenceRepository:
    """证据引用的存在性查询。

    目前只实现 ``msg``：``fact`` / ``doc`` 属知识模块，等 P5 建表后接入。
    未接入的类型返回空集（→ 调用方降级），而不是查一张不存在的表。
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_existing(self, refs: Sequence[EvidenceRef], *, conversation_id: str) -> set[str]:
        message_ids = [ref.ref_id for ref in refs if ref.kind is EvidenceKind.MESSAGE]
        if not message_ids:
            return set()

        rows = await self._session.execute(
            select(MessageRow.message_id).where(
                MessageRow.message_id.in_(message_ids),
                MessageRow.conversation_id == conversation_id,
            )
        )
        return {f"{EvidenceKind.MESSAGE.value}:{row[0]}" for row in rows}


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
