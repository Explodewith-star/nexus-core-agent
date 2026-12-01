"""conversation 模块的仓储实现（PostgreSQL）。

实现 application 层定义的 Protocol；领域层完全不知道 SQL 的存在。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, cast

from redis.asyncio import Redis
from sqlalchemy import Select, func, literal, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute

from nexus.modules.conversation.application.images import OBSERVATION_MAX_CHARS, sticker_md5s
from nexus.modules.conversation.application.ports import (
    HistoryCursor,
    HistoryMessage,
    InboundEventRecord,
    MoodState,
    OutboxMessage,
    PendingMessage,
    ReplyTurn,
)
from nexus.modules.conversation.domain.autonomy import AutonomyBudget, AutonomyRules
from nexus.modules.conversation.domain.conversation import Conversation
from nexus.modules.conversation.domain.episode import disclosure
from nexus.modules.conversation.domain.evidence import EvidenceKind, EvidenceRef
from nexus.modules.conversation.domain.mind import (
    Appraisal,
    Habituation,
    Mood,
    Reflection,
    ReflectionScope,
    Relationship,
)
from nexus.modules.conversation.domain.preference import (
    LearnedPreference,
    PreferenceState,
)
from nexus.modules.conversation.domain.send_quota import SendKind, SendRecord
from nexus.modules.conversation.domain.sticker_policy import StickerUse
from nexus.modules.conversation.domain.value_objects import (
    ConversationKind,
    ConversationScope,
    IncomingMessage,
)
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.modules.conversation.infrastructure.episode_memory import (
    _episode,
    episode_sources_available,
)
from nexus.modules.conversation.infrastructure.models import (
    AgentMoodRow,
    AgentPreferenceRow,
    AgentPreferenceSourceRow,
    AgentReflectionRow,
    AgentReflectionSourceRow,
    AgentThoughtRow,
    AutonomyBudgetRow,
    ChatActionRow,
    ConversationRow,
    EpisodeRow,
    EpisodeSourceBlockRow,
    GroupLearningChoiceRow,
    InboundEventRow,
    MessageRow,
    NudgeLogRow,
    RelationshipStateRow,
    SocialDeliveryRow,
    SocialDeliverySourceRow,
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
        display_name=row.display_name,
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
                    display_name=conversation.display_name,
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
                display_name=conversation.display_name,
                message_count=conversation.message_count,
                last_sequence=conversation.last_sequence,
                last_activity_at=conversation.last_activity_at,
                version=ConversationRow.version + 1,
            )
        )
        result = await self._session.execute(stmt)
        if getattr(result, "rowcount", 0) == 0:
            raise ConcurrencyConflictError("会话已被其他事务修改", conversation_id=conversation.id)


def _latest_group_learning(
    conversation_id: str | InstrumentedAttribute[str],
    channel_user_id: str | InstrumentedAttribute[str],
) -> Select[bool]:
    choice = GroupLearningChoiceRow
    return (
        select(choice.allowed)
        .where(
            choice.conversation_id == conversation_id,
            choice.channel_user_id == channel_user_id,
        )
        .order_by(
            choice.occurred_at.desc(),
            func.coalesce(choice.channel_sequence, -1).desc(),
            choice.message_id.desc(),
        )
        .limit(1)
    )


class SqlMessageRepository:
    """以 ``message_id`` 主键去重，避免同一条消息因不同幂等键被写两次。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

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
        if honor_group_learning and not memory_learning_blocked:
            choice = GroupLearningChoiceRow
            latest = _latest_group_learning(conversation_id, message.sender_channel_user_id)
            at_message = latest.where(
                tuple_(
                    choice.occurred_at,
                    func.coalesce(choice.channel_sequence, -1),
                    choice.message_id,
                )
                <= tuple_(
                    message.occurred_at,
                    message.channel_sequence if message.channel_sequence is not None else -1,
                    message.message_id,
                )
            )
            current, original = (
                await self._session.execute(
                    select(latest.scalar_subquery(), at_message.scalar_subquery())
                )
            ).one()
            memory_learning_blocked = current is False or original is False
        stmt = (
            pg_insert(MessageRow)
            .values(
                message_id=message.message_id,
                conversation_id=conversation_id,
                channel_sequence=message.channel_sequence,
                sender_channel_user_id=message.sender_channel_user_id,
                content=dict(content),
                occurred_at=message.occurred_at,
                memory_learning_blocked=memory_learning_blocked,
            )
            .on_conflict_do_nothing(index_elements=["message_id"])
        )
        inserted = await self._session.scalar(stmt.returning(MessageRow.message_id))
        if inserted is not None and honor_group_learning and group_learning_choice is not None:
            await self._session.execute(
                pg_insert(GroupLearningChoiceRow)
                .values(
                    message_id=inserted,
                    conversation_id=conversation_id,
                    channel_user_id=message.sender_channel_user_id,
                    allowed=group_learning_choice,
                    occurred_at=message.occurred_at,
                    channel_sequence=message.channel_sequence,
                )
                .on_conflict_do_nothing()
            )

    async def attach_observation(self, message_id: str, note: str) -> None:
        """幂等追加一条 ``media.observed`` 段；同一消息只留第一次看到的印象。"""
        text_note = " ".join(note.split())[:OBSERVATION_MAX_CHARS]
        if not text_note:
            return
        observation = json.dumps([{"type": "system", "event": "media.observed", "text": text_note}])
        # 用原生 SQL 而不是 JSONB 的 `+` 运算符：数组拼接与字符串拼接在
        # SQLAlchemy 里是同一个 `+`，编译结果取决于类型推断，读代码看不出对错。
        stmt = text(
            "UPDATE messages SET content = jsonb_set("
            "content, '{parts}', COALESCE(content->'parts', '[]'::jsonb) || CAST(:obs AS jsonb)) "
            "WHERE message_id = :message_id "
            "AND NOT (COALESCE(content->'parts', '[]'::jsonb) @> CAST(:obs AS jsonb))"
        )
        await self._session.execute(stmt, {"obs": observation, "message_id": message_id})


class RedisStickerUsageQuery:
    """Read sticker sends confirmed by the desktop adapter's message readback."""

    def __init__(self, redis: Redis, *, tenant_id: str, channel_instance_id: str) -> None:
        self._redis = redis
        scope = f"{tenant_id}:{channel_instance_id}"
        self._key = f"nexus:sticker:confirmed:{scope}"
        self._replies = f"nexus:reply:confirmed:{scope}"

    async def replies_since(self, conversation_id: str, since: datetime) -> int:
        return int(
            await self._redis.zcount(
                f"{self._replies}:{conversation_id}", f"({since.timestamp()}", "+inf"
            )
        )

    async def recent_sticker_uses(
        self, *, conversation_id: str, since: datetime
    ) -> Sequence[StickerUse]:
        return tuple(
            use for chat, use in await self.confirmed_uses(since) if chat == conversation_id
        )

    async def recent_global_sticker_uses(self, *, since: datetime) -> Sequence[StickerUse]:
        return tuple(use for _, use in await self.confirmed_uses(since))

    async def confirmed_uses(self, since: datetime) -> list[tuple[str, StickerUse]]:
        rows = await self._redis.zrangebyscore(
            self._key, since.timestamp(), "+inf", withscores=True
        )
        uses: list[tuple[str, StickerUse]] = []
        for member, at in cast("list[tuple[str, float]]", rows):
            _, chat, md5 = json.loads(member)
            uses.append((chat, StickerUse(md5=md5, at=datetime.fromtimestamp(at, UTC))))
        return uses


class SqlMemoryLearningPolicyStore:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        enforce_group_preferences: bool = False,
    ) -> None:
        self._session_factory = session_factory
        self._enforce_group_preferences = enforce_group_preferences

    async def block(self, *, conversation_id: str, message_ids: Sequence[str]) -> None:
        if message_ids:
            async with self._session_factory.begin() as session:
                await session.execute(
                    update(MessageRow)
                    .where(
                        MessageRow.conversation_id == conversation_id,
                        MessageRow.message_id.in_(message_ids),
                    )
                    .values(memory_learning_blocked=True)
                )

    async def blocked(self, *, conversation_id: str, message_ids: Sequence[str]) -> frozenset[str]:
        if not message_ids:
            return frozenset()
        stmt = select(MessageRow.message_id).where(
            MessageRow.conversation_id == conversation_id,
            MessageRow.message_id.in_(message_ids),
            MessageRow.memory_learning_blocked.is_(False),
        )
        if self._enforce_group_preferences:
            latest = _latest_group_learning(
                MessageRow.conversation_id, MessageRow.sender_channel_user_id
            )
            stmt = stmt.where(func.coalesce(latest.scalar_subquery(), True))
        async with self._session_factory() as session:
            allowed = await session.scalars(stmt)
            return frozenset(message_ids).difference(allowed)

    async def group_learning_enabled(self, conversation_id: str, channel_user_id: str) -> bool:
        async with self._session_factory() as session:
            allowed = await session.scalar(_latest_group_learning(conversation_id, channel_user_id))
            return allowed is not False

    @staticmethod
    async def source_allows_learning(
        session: AsyncSession, tenant_id: str, message_id: str
    ) -> bool:
        source = (
            await session.execute(
                select(MessageRow.conversation_id, MessageRow.sender_channel_user_id)
                .join(ConversationRow)
                .where(
                    ConversationRow.tenant_id == tenant_id,
                    MessageRow.message_id == message_id,
                    MessageRow.memory_learning_blocked.is_(False),
                )
                .with_for_update(read=True, of=(ConversationRow, MessageRow))
            )
        ).one_or_none()
        if source is None:
            return False
        masked = await session.scalar(
            select(EpisodeSourceBlockRow.message_id).where(
                EpisodeSourceBlockRow.tenant_id == tenant_id,
                EpisodeSourceBlockRow.message_id == message_id,
                EpisodeSourceBlockRow.reason_code == "record_withdrawn",
            )
        )
        if masked is not None:
            return False
        allowed = await session.scalar(_latest_group_learning(source[0], source[1]))
        return allowed is not False

    @staticmethod
    async def suppress_raw_sources(
        session: AsyncSession, tenant_id: str, source_ids: Sequence[str]
    ) -> None:
        if not source_ids:
            return
        rows = (
            select(MessageRow.message_id, ConversationRow.tenant_id, literal("record_withdrawn"))
            .join(ConversationRow)
            .where(ConversationRow.tenant_id == tenant_id, MessageRow.message_id.in_(source_ids))
        )
        await session.execute(
            pg_insert(EpisodeSourceBlockRow)
            .from_select(["message_id", "tenant_id", "reason_code"], rows)
            .on_conflict_do_nothing()
        )

    async def source_conversations(
        self,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        message_ids: Sequence[str],
    ) -> dict[str, str]:
        if not message_ids:
            return {}
        async with self._session_factory() as session:
            rows = await session.execute(
                select(MessageRow.message_id, MessageRow.conversation_id)
                .join(ConversationRow)
                .where(
                    ConversationRow.tenant_id == tenant_id,
                    ConversationRow.channel_type == channel_type,
                    ConversationRow.channel_instance_id == channel_instance_id,
                    MessageRow.message_id.in_(message_ids),
                    MessageRow.memory_learning_blocked.is_(False),
                    ~select(EpisodeSourceBlockRow.message_id)
                    .where(
                        EpisodeSourceBlockRow.tenant_id == tenant_id,
                        EpisodeSourceBlockRow.message_id == MessageRow.message_id,
                        EpisodeSourceBlockRow.reason_code != "record_withdrawn",
                    )
                    .exists(),
                )
            )
            return {message_id: conversation_id for message_id, conversation_id in rows}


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

    async def recent_speakers(
        self, *, conversation_id: str, since: datetime, limit: int
    ) -> Sequence[str]:
        """这个会话里最近说过话的人（按最后发言时间倒序，去重）。

        **为什么不复用 ``recent_messages``**：那个只取 Prompt 那十几条，
        而"能 @ 谁"要看的是"这个群里有过谁"。2026-11-24 实测：用户让她 @
        李孬蛋，她答「@不了，他不在我能叫到的名单里」——李孬蛋在那个群有
        400+ 条历史消息，只是当天没说话。认识一个人和刚跟他说过话是两件事。

        排除被遗忘挡住的消息（``episode_source_blocks``）：那些内容既不该
        进上下文，也不该让人重新出现在"可 @ 名单"里。
        """
        if limit <= 0:
            return []
        last_at = func.max(MessageRow.occurred_at).label("last_at")
        stmt = (
            select(MessageRow.sender_channel_user_id, last_at)
            .where(
                MessageRow.conversation_id == conversation_id,
                MessageRow.occurred_at >= since,
                MessageRow.sender_channel_user_id.is_not(None),
                ~select(EpisodeSourceBlockRow.message_id)
                .where(EpisodeSourceBlockRow.message_id == MessageRow.message_id)
                .exists(),
            )
            .group_by(MessageRow.sender_channel_user_id)
            .order_by(last_at.desc())
            .limit(limit)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()
        return [row.sender_channel_user_id for row in rows if row.sender_channel_user_id]

    async def recent_reply_turns(
        self, *, conversation_id: str, cursor: HistoryCursor, since: datetime, limit: int
    ) -> Sequence[ReplyTurn]:
        if limit <= 0:
            return []
        seq = func.coalesce(MessageRow.channel_sequence, -1)
        cursor_seq = cursor.channel_sequence if cursor.channel_sequence is not None else -1
        stmt = (
            select(
                MessageRow.message_id,
                MessageRow.sender_channel_user_id,
                ChatActionRow.occurred_at,
            )
            .join(
                ChatActionRow,
                (ChatActionRow.target_message_id == MessageRow.message_id)
                & (ChatActionRow.conversation_id == MessageRow.conversation_id),
            )
            .where(
                MessageRow.conversation_id == conversation_id,
                ChatActionRow.kind == "reply",
                or_(
                    ChatActionRow.reason_code.is_(None),
                    ~ChatActionRow.reason_code.like("nudge%"),
                ),
                ChatActionRow.occurred_at >= since,
                tuple_(MessageRow.occurred_at, seq, MessageRow.message_id)
                < tuple_(cursor.occurred_at, cursor_seq, cursor.message_id),
                ~select(EpisodeSourceBlockRow.message_id)
                .where(EpisodeSourceBlockRow.message_id == MessageRow.message_id)
                .exists(),
            )
            .order_by(
                MessageRow.occurred_at.desc(),
                seq.desc(),
                MessageRow.message_id.desc(),
                ChatActionRow.occurred_at.desc(),
            )
            .limit(limit)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()
        return [
            ReplyTurn(
                message_id=row.message_id,
                sender_channel_user_id=row.sender_channel_user_id,
                occurred_at=row.occurred_at,
            )
            for row in reversed(rows)
        ]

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
        invalid_delivery_sources = or_(
            select(EpisodeSourceBlockRow.message_id)
            .where(EpisodeSourceBlockRow.message_id == SocialDeliveryRow.source_message_id)
            .exists(),
            select(SocialDeliverySourceRow.message_id)
            .join(
                EpisodeSourceBlockRow,
                EpisodeSourceBlockRow.message_id == SocialDeliverySourceRow.message_id,
            )
            .where(SocialDeliverySourceRow.response_id == SocialDeliveryRow.response_id)
            .exists(),
        )
        invalidated_agent_echo = (
            select(SocialDeliveryRow.response_id)
            .where(
                SocialDeliveryRow.conversation_id == MessageRow.conversation_id,
                SocialDeliveryRow.received_ids.op("@>")(
                    func.jsonb_build_array(MessageRow.message_id)
                ),
                invalid_delivery_sources,
            )
            .exists()
        )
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
                ~select(EpisodeSourceBlockRow.message_id)
                .where(
                    EpisodeSourceBlockRow.message_id == MessageRow.message_id,
                )
                .exists()
            )
            .where(~invalidated_agent_echo)
            .where(
                tuple_(MessageRow.occurred_at, seq, MessageRow.message_id)
                < tuple_(cursor.occurred_at, cursor_seq, cursor.message_id)
            )
            .order_by(MessageRow.occurred_at.desc(), seq.desc(), MessageRow.message_id.desc())
            .limit(limit)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()
            message_ids = {row.message_id for row in rows}
            sources_by_message: dict[str, set[str]] = {}
            response_messages: dict[str, set[str]] = {}
            if message_ids:
                delivery_rows = (
                    await session.execute(
                        select(
                            SocialDeliveryRow.response_id,
                            SocialDeliveryRow.source_message_id,
                            SocialDeliveryRow.received_ids,
                        ).where(
                            SocialDeliveryRow.conversation_id == conversation_id,
                            or_(
                                *(
                                    SocialDeliveryRow.received_ids.op("@>")(
                                        func.jsonb_build_array(message_id)
                                    )
                                    for message_id in message_ids
                                )
                            ),
                        )
                    )
                ).all()
                response_ids = {row.response_id for row in delivery_rows}
                for delivery in delivery_rows:
                    echoed = message_ids.intersection(delivery.received_ids or ())
                    response_messages[delivery.response_id] = echoed
                    for message_id in echoed:
                        sources_by_message.setdefault(message_id, set()).add(
                            delivery.source_message_id
                        )
                if response_ids:
                    source_rows = (
                        await session.execute(
                            select(
                                SocialDeliverySourceRow.response_id,
                                SocialDeliverySourceRow.message_id,
                            ).where(SocialDeliverySourceRow.response_id.in_(response_ids))
                        )
                    ).all()
                    for response_id, source_message_id in source_rows:
                        for message_id in response_messages.get(response_id, ()):
                            sources_by_message.setdefault(message_id, set()).add(source_message_id)

        return [
            HistoryMessage(
                message_id=row.message_id,
                sender_channel_user_id=row.sender_channel_user_id,
                occurred_at=row.occurred_at,
                content=row.content or {},
                source_message_ids=tuple(sorted(sources_by_message.get(row.message_id, ()))),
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

    async def find_open_threads(self, *, since: datetime, limit: int) -> Sequence[PendingMessage]:
        """每个私聊会话的最后一条消息（P5 的话头检测入口）。

        用窗口函数 ``row_number()`` 取每个会话的第一名，而不是"先取所有消息
        再在 Python 里挑最后一条"：后者要遍历整个会话历史，消息一多就退化成
        全表拉取。（也没用 Postgres 的 ``DISTINCT ON``——同样的效果，但窗口
        函数不依赖方言，也不会踩 ``distinct()`` 的弃用告警。）

        **定序键必须与 ``find_pending`` / ``recent_messages`` 完全一致**
        （``occurred_at, channel_sequence, message_id``）：微信 ``create_time``
        只到秒，同一秒内的两条消息只靠时间取"最后一条"会取错，
        于是"她以为对方最后说的是上一句"。
        """
        ordered = (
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
            .where(ConversationRow.kind == "direct")
            .where(MessageRow.sender_channel_user_id.is_not(None))
        ).subquery()
        ranked = select(
            ordered,
            func.row_number()
            .over(
                partition_by=ordered.c.conversation_id,
                order_by=(
                    ordered.c.occurred_at.desc(),
                    func.coalesce(ordered.c.channel_sequence, -1).desc(),
                    ordered.c.message_id.desc(),
                ),
            )
            .label("rank"),
        ).subquery()
        stmt = (
            select(ranked)
            .where(ranked.c.rank == 1)
            .where(ranked.c.occurred_at >= since)
            .order_by(ranked.c.occurred_at)
            .limit(limit)
        )

        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()

        # "这句话是不是她说的"留给领域层判定：仓储不做业务判断。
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
        snapshot = state.to_dict()
        snapshot.pop("group_paused_until")
        stmt = (
            update(ConversationRow)
            .where(ConversationRow.conversation_id == conversation_id)
            .values(state=ConversationRow.state.op("||")(snapshot))
        )
        result = await self._session.execute(stmt)
        if getattr(result, "rowcount", 0) == 0:
            raise NotFoundError("会话不存在，无法保存 World State", conversation_id=conversation_id)

    async def set_group_pause(self, conversation_id: str, until: datetime | None) -> None:
        result = await self._session.execute(
            update(ConversationRow)
            .where(ConversationRow.conversation_id == conversation_id)
            .values(
                state=ConversationRow.state.op("||")(
                    {"group_paused_until": until.isoformat() if until is not None else None}
                )
            )
        )
        if getattr(result, "rowcount", 0) == 0:
            raise NotFoundError("会话不存在，无法设置群聊暂停", conversation_id=conversation_id)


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

    #: 主动发言的理由码集合（``ParticipationReason`` 的取值）。
    #:
    #: **每加一条"没人点她也开口"的决策路径，都必须加进这个集合**，
    #: 否则那条路径的发言会被账本记成被动，``proactive_daily`` 永远数不到它，
    #: 额度形同虚设。P5 的 ``follow_up`` 就漏过一次——症状是"她一天之内
    #: 反复主动找你"，而配额日志显示一切正常。
    #:
    #: 不含 ``continuation``：那是"跟她聊天的人继续说"，属于对方挑起的对话。
    #: 但它有自己的账（``_AMBIENT_REASONS``）——"不占主动额度"不等于"没有额度"，
    #: 2026-11-23 实测这一条的区别就是"两分钟六条"从哪里漏出去的。
    _PROACTIVE_REASONS = frozenset({"interest_match", "follow_up"})

    #: 自发发言的理由码集合：没人点她，她自己接了话。
    #:
    #: 它既不是被动（没有"对方找我"这个前提），也不是主动（不该吃掉
    #: ``proactive_daily=1``），所以走 ``SendKind.AMBIENT`` 的短/中窗口预算。
    #: 新增这类路径同样必须加进来，否则窗口预算数不到它。
    _AMBIENT_REASONS = frozenset({"continuation"})

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    @classmethod
    def _kind_of(cls, reason_code: str | None) -> SendKind:
        if reason_code in cls._PROACTIVE_REASONS:
            return SendKind.PROACTIVE
        if reason_code in cls._AMBIENT_REASONS:
            return SendKind.AMBIENT
        return SendKind.PASSIVE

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
                kind=self._kind_of(row.reason_code),
            )
            for row in rows
        ]

    async def last_agent_speech_at(self, *, conversation_id: str) -> datetime | None:
        """她在这个会话里**最近一次真的说出话**的时刻（轮次水位）。

        用 ``social_deliveries.delivered_at`` 而不是 ``chat_actions.occurred_at``：
        后者是"决定要说"的时刻，在打字之前几十秒。水位必须落在她**开口**那一刻，
        否则"她在打字期间到达的消息"会被判成下一轮——那正是 2026-11-23 那次
        连回两条的成因（消息 21:49:13 到，她 21:49:20 才说完）。

        只认 ``status='delivered'``：失败/过期的那条没被听见，不能算她说过。
        """
        stmt = select(func.max(SocialDeliveryRow.delivered_at)).where(
            SocialDeliveryRow.conversation_id == conversation_id,
            SocialDeliveryRow.status == "delivered",
        )
        async with self._session_factory() as session:
            value = (await session.execute(stmt)).scalar_one_or_none()
        return value

    async def count_proactive(self, *, since: datetime) -> int:
        """跨所有会话的主动发言条数。

        判定口径与 ``recent_sends`` **完全一致**（同一个理由码集合、同一个
        ``kind='reply'`` 前提）——两处口径不一致的后果是"单群说没超、
        全局说超了"，或者反过来，排查时会耗掉一整天。
        """
        stmt = (
            select(func.count())
            .select_from(ChatActionRow)
            .where(ChatActionRow.kind == "reply")
            .where(ChatActionRow.reason_code.in_(self._PROACTIVE_REASONS))
            .where(ChatActionRow.occurred_at >= since)
        )
        async with self._session_factory() as session:
            return int((await session.execute(stmt)).scalar_one())


class SqlEvidenceRepository:
    """证据引用的存在性查询。

    目前只实现 ``msg``：``fact`` / ``doc`` 属知识模块，等 P5 建表后接入。
    未接入的类型返回空集（→ 调用方降级），而不是查一张不存在的表。
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_existing(
        self,
        refs: Sequence[EvidenceRef],
        *,
        conversation_id: str,
        requester: str | None = None,
        at: datetime | None = None,
        target_message_id: str | None = None,
    ) -> set[str]:
        message_ids = [ref.ref_id for ref in refs if ref.kind is EvidenceKind.MESSAGE]
        existing: set[str] = set()
        if message_ids:
            rows = await self._session.execute(
                select(MessageRow.message_id).where(
                    MessageRow.message_id.in_(message_ids),
                    MessageRow.conversation_id == conversation_id,
                    ~select(EpisodeSourceBlockRow.message_id)
                    .where(
                        EpisodeSourceBlockRow.message_id == MessageRow.message_id,
                    )
                    .exists(),
                    ~select(SocialDeliveryRow.response_id)
                    .where(
                        or_(
                            select(EpisodeSourceBlockRow.message_id)
                            .where(
                                EpisodeSourceBlockRow.message_id
                                == SocialDeliveryRow.source_message_id
                            )
                            .exists(),
                            select(SocialDeliverySourceRow.message_id)
                            .join(
                                EpisodeSourceBlockRow,
                                EpisodeSourceBlockRow.message_id
                                == SocialDeliverySourceRow.message_id,
                            )
                            .where(
                                SocialDeliverySourceRow.response_id == SocialDeliveryRow.response_id
                            )
                            .exists(),
                        ),
                        SocialDeliveryRow.conversation_id == MessageRow.conversation_id,
                        SocialDeliveryRow.received_ids.op("@>")(
                            func.jsonb_build_array(MessageRow.message_id)
                        ),
                    )
                    .exists(),
                )
            )
            existing |= {f"msg:{row[0]}" for row in rows}
        episode_ids = [ref.ref_id for ref in refs if ref.kind is EvidenceKind.EPISODE]
        current = await self._session.get(ConversationRow, conversation_id) if episode_ids else None
        if current is not None and requester is not None and at is not None:
            target = (
                await self._session.get(MessageRow, target_message_id)
                if target_message_id
                else None
            )
            cursor_key = (
                tuple_(
                    target.occurred_at,
                    target.channel_sequence if target.channel_sequence is not None else -1,
                    target.message_id,
                )
                if target is not None and target.conversation_id == conversation_id
                else tuple_(at, -1, "")
            )
            episode_rows = (
                await self._session.scalars(
                    select(EpisodeRow)
                    .where(
                        EpisodeRow.episode_id.in_(episode_ids),
                        EpisodeRow.tenant_id == current.tenant_id,
                        EpisodeRow.channel_type == current.channel_type,
                        EpisodeRow.channel_instance_id == current.channel_instance_id,
                        select(MessageRow.message_id)
                        .where(
                            MessageRow.message_id == EpisodeRow.source_message_id,
                            tuple_(
                                MessageRow.occurred_at,
                                func.coalesce(MessageRow.channel_sequence, -1),
                                MessageRow.message_id,
                            )
                            < cursor_key,
                        )
                        .exists(),
                        EpisodeRow.expires_at > at,
                        episode_sources_available(),
                    )
                    .with_for_update()
                )
            ).all()
            for row in episode_rows:
                if disclosure(
                    _episode(row),
                    requester=requester,
                    direct=current.kind == "direct",
                    conversation_id=conversation_id,
                    now=at,
                ):
                    existing.add(f"episode:{row.episode_id}")
        return existing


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
    ) -> Sequence[Reflection]:
        if require_sources and not all((tenant_id, channel_type, channel_instance_id)):
            return ()
        has_sources = (
            select(AgentReflectionSourceRow.reflection_id)
            .where(AgentReflectionSourceRow.reflection_id == AgentReflectionRow.reflection_id)
            .exists()
        )
        has_blocked_sources = (
            select(AgentReflectionSourceRow.reflection_id)
            .join(
                EpisodeSourceBlockRow,
                EpisodeSourceBlockRow.message_id == AgentReflectionSourceRow.message_id,
            )
            .where(AgentReflectionSourceRow.reflection_id == AgentReflectionRow.reflection_id)
            .exists()
        )
        statement = (
            select(AgentReflectionRow)
            .where(
                AgentReflectionRow.agent_id == agent_id,
                AgentReflectionRow.subject_id == subject_id,
                ~has_blocked_sources,
            )
            .order_by(AgentReflectionRow.created_at.desc())
            .limit(max(limit * 4, limit))
        )
        if require_sources:
            statement = statement.where(has_sources)
        rows = (await self._session.execute(statement)).scalars().all()
        if not rows:
            return ()
        source_rows = (
            await self._session.execute(
                select(
                    AgentReflectionSourceRow.reflection_id,
                    AgentReflectionSourceRow.message_id,
                    ConversationRow.tenant_id,
                    ConversationRow.channel_type,
                    ConversationRow.channel_instance_id,
                )
                .join(MessageRow, MessageRow.message_id == AgentReflectionSourceRow.message_id)
                .join(
                    ConversationRow, ConversationRow.conversation_id == MessageRow.conversation_id
                )
                .where(
                    AgentReflectionSourceRow.reflection_id.in_([row.reflection_id for row in rows])
                )
                .order_by(AgentReflectionSourceRow.message_id)
            )
        ).all()
        sources_by_reflection: dict[int, list[tuple[str, str, str, str]]] = {}
        for (
            reflection_id,
            message_id,
            source_tenant,
            source_channel,
            source_instance,
        ) in source_rows:
            sources_by_reflection.setdefault(reflection_id, []).append(
                (message_id, source_tenant, source_channel, source_instance)
            )
        valid_rows = []
        for row in rows:
            sources = sources_by_reflection.get(row.reflection_id, [])
            if require_sources and not sources:
                continue
            if tenant_id is not None and any(source[1] != tenant_id for source in sources):
                continue
            if channel_type is not None and any(source[2] != channel_type for source in sources):
                continue
            if channel_instance_id is not None and any(
                source[3] != channel_instance_id for source in sources
            ):
                continue
            valid_rows.append(row)
        return [
            Reflection(
                insight=row.insight,
                confidence=row.confidence,
                created_at=row.created_at,
                scope=ReflectionScope(row.scope),
                source_message_ids=tuple(
                    source[0] for source in sources_by_reflection.get(row.reflection_id, ())
                ),
            )
            for row in valid_rows[:limit]
        ]

    async def add(
        self,
        reflection: Reflection,
        *,
        agent_id: str,
        subject_id: str,
        conversation_id: str | None,
    ) -> None:
        source_message_ids = tuple(sorted(set(reflection.source_message_ids)))
        if source_message_ids:
            if conversation_id is None:
                raise ValueError("Reflection sources require a conversation scope")
            conversation = await self._session.get(ConversationRow, conversation_id)
            if conversation is None:
                raise ValueError("Reflection conversation is missing")
            scoped_sources = set(
                (
                    await self._session.scalars(
                        select(MessageRow.message_id)
                        .join(
                            ConversationRow,
                            ConversationRow.conversation_id == MessageRow.conversation_id,
                        )
                        .where(
                            MessageRow.message_id.in_(source_message_ids),
                            ConversationRow.tenant_id == conversation.tenant_id,
                            ConversationRow.channel_type == conversation.channel_type,
                            ConversationRow.channel_instance_id == conversation.channel_instance_id,
                        )
                    )
                ).all()
            )
            if scoped_sources != set(source_message_ids):
                raise ValueError("Reflection sources are missing or outside their channel scope")
        row = AgentReflectionRow(
            agent_id=agent_id,
            scope=reflection.scope.value,
            subject_id=subject_id,
            conversation_id=conversation_id,
            insight=reflection.insight,
            confidence=reflection.confidence,
            created_at=reflection.created_at,
        )
        self._session.add(row)
        await self._session.flush()
        self._session.add_all(
            AgentReflectionSourceRow(reflection_id=row.reflection_id, message_id=message_id)
            for message_id in source_message_ids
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
            .outerjoin(
                EpisodeSourceBlockRow,
                EpisodeSourceBlockRow.message_id == MessageRow.message_id,
            )
            .where(
                ConversationRow.tenant_id == tenant_id,
                ConversationRow.channel_type == channel_type,
                ConversationRow.channel_instance_id == channel_instance_id,
                EpisodeSourceBlockRow.message_id.is_(None),
                MessageRow.memory_learning_blocked.is_(False),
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


class SqlPreferenceRepository:
    """长出来的偏好。见 ``PreferenceRepository`` 端口说明。

    **G1（拒绝自我繁殖）不在这里实现**：本仓储只能拿到调用方给它的
    ``endorser``，而"endorser 必须是别人"这件事由应用层判定（它有 sender 信息）。
    刻意不在这一层猜：把"是不是她自己说的"这种判断放进仓储，
    会让数据层依赖业务语义，也难测。
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def active(
        self,
        agent_id: str,
        *,
        require_sources: bool = False,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> Sequence[LearnedPreference]:
        if require_sources and not all((tenant_id, channel_type, channel_instance_id)):
            return ()
        statement = (
            select(AgentPreferenceRow)
            .where(
                AgentPreferenceRow.agent_id == agent_id,
                AgentPreferenceRow.state != PreferenceState.ARCHIVED.value,
            )
            .order_by(AgentPreferenceRow.strength.desc())
        )
        rows = (await self._session.execute(statement)).scalars().all()
        source_rows = await self._sources(
            agent_id=agent_id,
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
        )
        tracked_by_topic: dict[str, list[Any]] = {}
        for source in source_rows:
            tracked_by_topic.setdefault(source.topic_key, []).append(source)
        preferences: list[LearnedPreference] = []
        for row in rows:
            tracked = tracked_by_topic.get(row.topic_key, [])
            if tracked:
                endorsers = tuple(sorted({source.endorser for source in tracked}))
                state = PreferenceState.LIKE if len(endorsers) >= 2 else PreferenceState.CURIOUS
                strength = min(row.strength, min(0.8, 0.3 + 0.25 * (len(endorsers) - 1)))
                source_message_ids = tuple(sorted({source.message_id for source in tracked}))
            else:
                if require_sources or await self._has_sources(
                    agent_id=agent_id, topic_key=row.topic_key
                ):
                    continue
                endorsers = tuple(row.endorsers or ())
                state = PreferenceState(row.state)
                strength = row.strength
                source_message_ids = ()
            preferences.append(
                LearnedPreference(
                    pref_id=row.topic_key,
                    topic=row.topic,
                    state=state,
                    strength=strength,
                    endorsers=endorsers,
                    source_message_ids=source_message_ids,
                )
            )
        return preferences

    async def candidates(
        self,
        agent_id: str,
        *,
        since: datetime,
        require_sources: bool = False,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> Sequence[tuple[str, tuple[str, ...], int]]:
        if require_sources and not all((tenant_id, channel_type, channel_instance_id)):
            return ()
        statement = select(
            AgentPreferenceRow.topic_key,
            AgentPreferenceRow.endorsers,
            AgentPreferenceRow.seen_count,
        ).where(
            AgentPreferenceRow.agent_id == agent_id,
            AgentPreferenceRow.state != PreferenceState.ARCHIVED.value,
            AgentPreferenceRow.last_seen_at >= since,
        )
        rows = (await self._session.execute(statement)).all()
        source_rows = await self._sources(
            agent_id=agent_id,
            since=since,
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
        )
        tracked_by_topic: dict[str, list[Any]] = {}
        for source in source_rows:
            tracked_by_topic.setdefault(source.topic_key, []).append(source)
        candidates: list[tuple[str, tuple[str, ...], int]] = []
        for row in rows:
            tracked = tracked_by_topic.get(row.topic_key, [])
            if tracked:
                candidates.append(
                    (
                        row.topic_key,
                        tuple(sorted({source.endorser for source in tracked})),
                        len(tracked),
                    )
                )
            elif require_sources or await self._has_sources(
                agent_id=agent_id, topic_key=row.topic_key
            ):
                continue
            else:
                candidates.append((row.topic_key, tuple(row.endorsers or ()), int(row.seen_count)))
        return candidates

    async def record_candidate(
        self,
        *,
        agent_id: str,
        topic_key: str,
        topic: str,
        endorser: str,
        occurred_at: datetime,
        source_message_id: str | None = None,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> None:
        if source_message_id is not None:
            if not all((tenant_id, channel_type, channel_instance_id)):
                raise ValueError("Preference source provenance requires a complete channel scope")
            source_exists = await self._session.scalar(
                select(MessageRow.message_id)
                .join(
                    ConversationRow, ConversationRow.conversation_id == MessageRow.conversation_id
                )
                .where(
                    MessageRow.message_id == source_message_id,
                    ConversationRow.tenant_id == tenant_id,
                    ConversationRow.channel_type == channel_type,
                    ConversationRow.channel_instance_id == channel_instance_id,
                )
                .limit(1)
            )
            if source_exists is None:
                raise ValueError("Preference source is missing or outside its channel scope")
        row = await self._session.get(AgentPreferenceRow, (agent_id, topic_key))
        if row is None:
            self._session.add(
                AgentPreferenceRow(
                    agent_id=agent_id,
                    topic_key=topic_key,
                    topic=topic,
                    state=PreferenceState.CURIOUS.value,
                    strength=0.3,
                    endorsers=[endorser],
                    seen_count=1,
                    first_seen_at=occurred_at,
                    last_seen_at=occurred_at,
                )
            )
            await self._session.flush()
        else:
            # 同一话题再次被提到：累加推荐人（去重），更新次数与时间。
            endorsers = list(dict.fromkeys([*(row.endorsers or []), endorser]))
            row.endorsers = endorsers
            row.seen_count = row.seen_count + 1
            row.last_seen_at = occurred_at
        if source_message_id is not None:
            await self._session.execute(
                pg_insert(AgentPreferenceSourceRow)
                .values(
                    agent_id=agent_id,
                    topic_key=topic_key,
                    message_id=source_message_id,
                    endorser=endorser,
                    occurred_at=occurred_at,
                )
                .on_conflict_do_nothing()
            )
            await self._session.flush()

    async def _has_sources(self, *, agent_id: str, topic_key: str) -> bool:
        return bool(
            await self._session.scalar(
                select(AgentPreferenceSourceRow.message_id)
                .where(
                    AgentPreferenceSourceRow.agent_id == agent_id,
                    AgentPreferenceSourceRow.topic_key == topic_key,
                )
                .limit(1)
            )
        )

    async def _sources(
        self,
        *,
        agent_id: str,
        since: datetime | None = None,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> Sequence[Any]:
        statement = (
            select(
                AgentPreferenceSourceRow.topic_key,
                AgentPreferenceSourceRow.message_id,
                AgentPreferenceSourceRow.endorser,
                AgentPreferenceSourceRow.occurred_at,
            )
            .join(MessageRow, MessageRow.message_id == AgentPreferenceSourceRow.message_id)
            .join(ConversationRow, ConversationRow.conversation_id == MessageRow.conversation_id)
            .outerjoin(
                EpisodeSourceBlockRow,
                EpisodeSourceBlockRow.message_id == AgentPreferenceSourceRow.message_id,
            )
            .where(
                AgentPreferenceSourceRow.agent_id == agent_id,
                EpisodeSourceBlockRow.message_id.is_(None),
            )
            .order_by(AgentPreferenceSourceRow.topic_key, AgentPreferenceSourceRow.message_id)
        )
        if tenant_id is not None:
            statement = statement.where(ConversationRow.tenant_id == tenant_id)
        if channel_type is not None:
            statement = statement.where(ConversationRow.channel_type == channel_type)
        if channel_instance_id is not None:
            statement = statement.where(ConversationRow.channel_instance_id == channel_instance_id)
        if since is not None:
            statement = statement.where(AgentPreferenceSourceRow.occurred_at >= since)
        return (await self._session.execute(statement)).all()

    async def promote(self, *, agent_id: str, topic_key: str, state: str, strength: float) -> None:
        row = await self._session.get(AgentPreferenceRow, (agent_id, topic_key))
        if row is None:
            return
        row.state = state
        row.strength = max(0.0, min(1.0, strength))

    async def decay(
        self, *, agent_id: str, now: datetime, half_life_days: int, archive_days: int
    ) -> int:
        """按"多久没人提起"降权/归档。返回归档条数。

        **必须有衰减**：没有衰减的偏好像单向棘轮，只会越来越多、越来越强，
        最后她"什么都喜欢"——那等于没有偏好。
        """
        statement = select(AgentPreferenceRow).where(
            AgentPreferenceRow.agent_id == agent_id,
            AgentPreferenceRow.state != PreferenceState.ARCHIVED.value,
        )
        rows = (await self._session.execute(statement)).scalars().all()
        archived = 0
        for row in rows:
            idle_days = (now - row.last_seen_at).days
            if idle_days >= archive_days:
                row.state = PreferenceState.ARCHIVED.value
                archived += 1
            elif idle_days >= half_life_days:
                row.strength = max(0.05, row.strength * 0.5)
        return archived


class SqlStickerInboundQuery:
    """读一条入站消息里的原生表情 md5（``messages.content`` 是唯一事实来源）。"""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def stickers_in(self, message_id: str) -> tuple[str, ...]:
        stmt = select(MessageRow.content).where(MessageRow.message_id == message_id)
        async with self._session_factory() as session:
            content = await session.scalar(stmt)
        if not isinstance(content, Mapping):
            return ()
        return sticker_md5s(content)
