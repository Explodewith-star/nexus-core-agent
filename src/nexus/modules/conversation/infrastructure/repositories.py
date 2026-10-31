"""conversation 模块的仓储实现（PostgreSQL）。

实现 application 层定义的 Protocol；领域层完全不知道 SQL 的存在。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.ports import (
    HistoryCursor,
    HistoryMessage,
    InboundEventRecord,
    MoodState,
    OutboxMessage,
    PendingMessage,
)
from nexus.modules.conversation.domain.autonomy import AutonomyBudget, AutonomyRules
from nexus.modules.conversation.domain.conversation import Conversation
from nexus.modules.conversation.domain.evidence import EvidenceKind, EvidenceRef
from nexus.modules.conversation.domain.mind import (
    Appraisal,
    Habituation,
    Mood,
    Reflection,
    ReflectionScope,
    Relationship,
)
from nexus.modules.conversation.domain.send_quota import SendKind, SendRecord
from nexus.modules.conversation.domain.value_objects import (
    ConversationKind,
    ConversationScope,
    IncomingMessage,
)
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.modules.conversation.infrastructure.models import (
    AgentMoodRow,
    AgentReflectionRow,
    AgentThoughtRow,
    AutonomyBudgetRow,
    ChatActionRow,
    ConversationRow,
    InboundEventRow,
    MessageRow,
    NudgeLogRow,
    RelationshipStateRow,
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


class SqlConversationHistoryQuery:
    """取会话最近若干条消息，供 Prompt 的「最近对话」段。

    为什么必须按 ``occurred_at`` 而不是 ``channel_sequence`` 排序：
    后者是渠道侧序号，跨渠道不可比（一个通道给 local_id，另一个给毫秒
    时间戳），而 ``occurred_at`` 是归一后的语义时间。

    ``before`` 排他上界是硬要求：当前正在处理的这条消息若也进历史，
    Prompt 里会同时出现两份，模型容易把上一轮的问题重复回答。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def recent_messages(
        self,
        *,
        conversation_id: str,
        cursor: HistoryCursor,
        limit: int,
    ) -> Sequence[HistoryMessage]:
        if limit <= 0:
            return []
        # 定序键 (occurred_at, channel_sequence, message_id) 必须与
        # SqlPendingMessageQuery.find_pending 完全一致，否则"历史上界"与实际
        # 处理顺序会对不上。用元组比较而不是逐个字段写条件：
        # 手写容易漏掉某一层，元组比较是数据库原生语义，没有歧义。
        seq = func.coalesce(MessageRow.channel_sequence, -1)
        cursor_seq = cursor.channel_sequence if cursor.channel_sequence is not None else -1
        # 先按时间倒序取最近 N 条，再在 Python 里翻回正序：
        # 直接正序 LIMIT 拿到的是"最早的 N 条"，那是会话开头而不是最近。
        stmt = (
            select(
                MessageRow.message_id,
                MessageRow.sender_channel_user_id,
                MessageRow.occurred_at,
                MessageRow.content,
            )
            .where(MessageRow.conversation_id == conversation_id)
            .where(
                tuple_(MessageRow.occurred_at, seq, MessageRow.message_id)
                < tuple_(cursor.occurred_at, cursor_seq, cursor.message_id)
            )
            .order_by(MessageRow.occurred_at.desc(), seq.desc(), MessageRow.message_id.desc())
            .limit(limit)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()

        return [
            HistoryMessage(
                message_id=row.message_id,
                sender_channel_user_id=row.sender_channel_user_id,
                occurred_at=row.occurred_at,
                content=row.content or {},
            )
            for row in reversed(rows)
        ]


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
                MessageRow.channel_sequence,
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
            # 与 SqlConversationHistoryQuery 的定序键保持一致：微信时间戳只到秒，
            # 同一秒内的消息必须靠渠道序号区分先后，否则"历史上界"会错位。
            .order_by(
                MessageRow.occurred_at,
                func.coalesce(MessageRow.channel_sequence, -1),
                MessageRow.message_id,
            )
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
                channel_sequence=row.channel_sequence,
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
        model_reason: str | None = None,
        cost_micro_usd: int = 0,
    ) -> None:
        self._session.add(
            ChatActionRow(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                kind=kind,
                target_message_id=target_message_id,
                reason_code=reason_code,
                model_reason=model_reason,
                cost_micro_usd=cost_micro_usd,
                occurred_at=occurred_at,
            )
        )


class SqlSendLedgerQuery:
    """从 ``chat_actions`` 里读"这个会话最近说过几条"（W2 配额）。

    只取 ``kind='reply'``：那是"决定要发并且已经进 outbox"的审计行，
    ``no_reply`` 不算说话。用 ``occurred_at`` 而不是 ``created_at``——
    配额是照着"对话时间轴"限流，不是照着入库时间。
    """

    #: 主动发言的唯一理由码。``ParticipationReason.INTEREST_MATCH`` 的取值。
    _PROACTIVE_REASON = "interest_match"

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def recent_sends(self, *, conversation_id: str, since: datetime) -> Sequence[SendRecord]:
        stmt = (
            select(ChatActionRow.occurred_at, ChatActionRow.reason_code)
            .where(ChatActionRow.conversation_id == conversation_id)
            .where(ChatActionRow.kind == "reply")
            .where(ChatActionRow.occurred_at >= since)
            .order_by(ChatActionRow.occurred_at)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()

        return [
            SendRecord(
                conversation_id=conversation_id,
                sent_at=row.occurred_at,
                kind=(
                    SendKind.PROACTIVE
                    if row.reason_code == self._PROACTIVE_REASON
                    else SendKind.PASSIVE
                ),
            )
            for row in rows
        ]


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


class SqlAgentMindRepository:
    """心情（单行）与关系（每人一行）的 upsert。

    用 ``pg_insert(...).on_conflict_do_update`` 而不是"先查再写"：两个 worker
    和调试请求可能同时演化同一份状态，先查再写会互相覆盖。ON CONFLICT
    是单语句原子操作，最后写入者胜——这里可以接受，因为状态本身是
    单调演化的（衰减 + 有限增量），丢一次并发更新最多晚一轮才生效。
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load_mood(self, agent_id: str) -> MoodState | None:
        row = await self._session.get(AgentMoodRow, agent_id)
        if row is None:
            return None
        habituation = Habituation(
            appraisal=(
                None if row.last_appraisal is None else _appraisal_or_none(row.last_appraisal)
            ),
            streak=row.appraisal_streak,
            at=row.appraisal_at,
        )
        return MoodState(
            mood=Mood(valence=row.valence, arousal=row.arousal, patience=row.patience),
            evolved_at=row.updated_at,
            habituation=habituation,
        )

    async def save_mood(self, agent_id: str, state: MoodState, *, now: datetime) -> None:
        statement = pg_insert(AgentMoodRow).values(
            agent_id=agent_id,
            valence=state.mood.valence,
            arousal=state.mood.arousal,
            patience=state.mood.patience,
            updated_at=now,
            last_appraisal=(
                None if state.habituation.appraisal is None else state.habituation.appraisal.value
            ),
            appraisal_streak=state.habituation.streak,
            appraisal_at=state.habituation.at,
        )
        await self._session.execute(
            statement.on_conflict_do_update(
                index_elements=[AgentMoodRow.agent_id],
                set_={
                    "valence": statement.excluded.valence,
                    "arousal": statement.excluded.arousal,
                    "patience": statement.excluded.patience,
                    "updated_at": statement.excluded.updated_at,
                    "last_appraisal": statement.excluded.last_appraisal,
                    "appraisal_streak": statement.excluded.appraisal_streak,
                    "appraisal_at": statement.excluded.appraisal_at,
                },
            )
        )

    async def load_relationship(
        self, *, agent_id: str, channel_user_id: str
    ) -> Relationship | None:
        row = await self._session.get(RelationshipStateRow, (agent_id, channel_user_id))
        if row is None:
            return None
        return Relationship(
            familiarity=row.familiarity,
            warmth=row.warmth,
            attitude=row.attitude,
            interaction_count=row.interaction_count,
            last_interaction_at=row.last_interaction_at,
            stonewalled_until=row.stonewalled_until,
        )

    async def save_relationship(
        self,
        *,
        agent_id: str,
        channel_user_id: str,
        relationship: Relationship,
        now: datetime,
    ) -> None:
        statement = pg_insert(RelationshipStateRow).values(
            agent_id=agent_id,
            channel_user_id=channel_user_id,
            familiarity=relationship.familiarity,
            warmth=relationship.warmth,
            attitude=relationship.attitude,
            interaction_count=relationship.interaction_count,
            last_interaction_at=relationship.last_interaction_at,
            stonewalled_until=relationship.stonewalled_until,
            updated_at=now,
        )
        await self._session.execute(
            statement.on_conflict_do_update(
                index_elements=[
                    RelationshipStateRow.agent_id,
                    RelationshipStateRow.channel_user_id,
                ],
                set_={
                    "familiarity": statement.excluded.familiarity,
                    "warmth": statement.excluded.warmth,
                    "attitude": statement.excluded.attitude,
                    "interaction_count": statement.excluded.interaction_count,
                    "last_interaction_at": statement.excluded.last_interaction_at,
                    "stonewalled_until": statement.excluded.stonewalled_until,
                    "updated_at": statement.excluded.updated_at,
                },
            )
        )


class SqlAgentThoughtRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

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
        self._session.add(
            AgentThoughtRow(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                message_id=message_id,
                thought=thought,
                appraisal=appraisal,
                occurred_at=occurred_at,
            )
        )
        await self._session.flush()


class SqlAgentReflectionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def recent(self, *, agent_id: str, subject_id: str, limit: int) -> Sequence[Reflection]:
        statement = (
            select(AgentReflectionRow)
            .where(
                AgentReflectionRow.agent_id == agent_id,
                AgentReflectionRow.subject_id == subject_id,
            )
            .order_by(AgentReflectionRow.created_at.desc())
            .limit(limit)
        )
        rows = (await self._session.execute(statement)).scalars().all()
        return [
            Reflection(
                insight=row.insight,
                confidence=row.confidence,
                created_at=row.created_at,
                scope=ReflectionScope(row.scope),
            )
            for row in rows
        ]

    async def add(
        self,
        reflection: Reflection,
        *,
        agent_id: str,
        subject_id: str,
        conversation_id: str | None,
    ) -> None:
        self._session.add(
            AgentReflectionRow(
                agent_id=agent_id,
                scope=reflection.scope.value,
                subject_id=subject_id,
                conversation_id=conversation_id,
                insight=reflection.insight,
                confidence=reflection.confidence,
                created_at=reflection.created_at,
            )
        )
        await self._session.flush()

    async def count_since(self, *, agent_id: str, since: datetime) -> int:
        statement = (
            select(func.count())
            .select_from(AgentReflectionRow)
            .where(
                AgentReflectionRow.agent_id == agent_id,
                AgentReflectionRow.created_at >= since,
            )
        )
        return int((await self._session.execute(statement)).scalar_one())

    async def last_created_at(self, *, agent_id: str, subject_id: str) -> datetime | None:
        statement = (
            select(AgentReflectionRow.created_at)
            .where(
                AgentReflectionRow.agent_id == agent_id,
                AgentReflectionRow.subject_id == subject_id,
            )
            .order_by(AgentReflectionRow.created_at.desc())
            .limit(1)
        )
        return (await self._session.execute(statement)).scalar_one_or_none()


class SqlNudgeLedger:
    """拍一拍额度流水。见 ``NudgeLedger`` 端口说明。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def recent_user_nudges(
        self, *, agent_id: str, channel_user_id: str, since: datetime
    ) -> Sequence[tuple[datetime, bool]]:
        statement = (
            select(NudgeLogRow.occurred_at, NudgeLogRow.responded)
            .where(
                NudgeLogRow.agent_id == agent_id,
                NudgeLogRow.channel_user_id == channel_user_id,
                NudgeLogRow.occurred_at >= since,
            )
            .order_by(NudgeLogRow.occurred_at.desc())
        )
        rows = (await self._session.execute(statement)).all()
        return [(row[0], bool(row[1])) for row in rows]

    async def count_unit(self, *, agent_id: str, since: datetime) -> int:
        statement = (
            select(func.count())
            .select_from(NudgeLogRow)
            .where(
                NudgeLogRow.agent_id == agent_id,
                NudgeLogRow.occurred_at >= since,
                NudgeLogRow.responded.is_(True),
            )
        )
        return int((await self._session.execute(statement)).scalar_one())

    async def record(
        self,
        *,
        agent_id: str,
        channel_user_id: str,
        conversation_id: str,
        responded: bool,
        declined: bool,
        occurred_at: datetime,
    ) -> None:
        self._session.add(
            NudgeLogRow(
                agent_id=agent_id,
                channel_user_id=channel_user_id,
                conversation_id=conversation_id,
                responded=responded,
                declined=declined,
                occurred_at=occurred_at,
            )
        )
        await self._session.flush()


def _appraisal_or_none(raw: str) -> Appraisal | None:
    try:
        return Appraisal(raw)
    except ValueError:
        return None


class SqlPersonMessageQuery:
    """某人跨所有会话的近期发言。见 ``PersonMessageQuery`` 端口说明。

    过滤条件里带 ``channel_type`` / ``channel_instance_id``：
    **同一个人在不同渠道实例下不是同一个人**（一个微信号 vs 一个企微账号）。
    少了这两个条件，跨渠道实例的消息会混进同一次反思。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def recent_by_person(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        exclude_sender: str,
        limit: int,
    ) -> Sequence[HistoryMessage]:
        statement = (
            select(
                MessageRow.message_id,
                MessageRow.sender_channel_user_id,
                MessageRow.occurred_at,
                MessageRow.content,
            )
            .join(ConversationRow, ConversationRow.conversation_id == MessageRow.conversation_id)
            .where(
                ConversationRow.tenant_id == tenant_id,
                ConversationRow.channel_type == channel_type,
                ConversationRow.channel_instance_id == channel_instance_id,
                or_(
                    MessageRow.sender_channel_user_id == channel_user_id,
                    MessageRow.sender_channel_user_id == exclude_sender,
                ),
            )
            .order_by(MessageRow.occurred_at.desc())
            .limit(limit)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(statement)).all()
        return [
            HistoryMessage(
                message_id=row[0],
                sender_channel_user_id=row[1],
                occurred_at=row[2],
                content=row[3],
            )
            for row in reversed(rows)
        ]
