"""``agent_knowledge`` 的 PostgreSQL 实现（D1）。

两件事必须一起做，否则会留下中间态：

1. **supersede 与插入在同一事务**：同 ``topic`` 只有一条 ACTIVE（部分唯一索引），
   所以"教第二次"必须是「旧行 ``valid_to`` 打上 + ``superseded_by_id`` 指新 id」
   与「插新行」同时成功。自引用外键是 DEFERRABLE，正是为了这个顺序能在同一 flush 内完成。
2. **``valid_to`` 严格晚于 ``valid_from``**：微信 ``create_time`` 只到秒，同秒改口很常见；
   不推 1 秒会被 ``ck_knowledge_valid_interval`` 拒绝，更新直接丢失（`fact_records` 已踩过）。

读取不做向量相似度：教语录时用户会连说「九十四劫」「九十九次劫」，最近邻会把两条都召回来
——那正是今天答错的那一次。改成「话题出现在原话里」的确定性匹配，宁少不多。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, DateTime, cast, delete, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.content import text_of
from nexus.modules.conversation.application.ports import PendingMessage
from nexus.modules.conversation.domain.knowledge import (
    Consent,
    KnowledgeEntry,
    KnowledgeKind,
    LockState,
    Sensitivity,
    SensitivitySource,
    visible_for_audience,
)
from nexus.modules.conversation.domain.value_objects import ConversationKind
from nexus.modules.conversation.infrastructure.models import (
    AgentKnowledgeRow,
    ConversationRow,
    EpisodeSourceBlockRow,
    MessageRow,
    PendingTeachingRow,
)
from nexus.modules.conversation.infrastructure.repositories import SqlMemoryLearningPolicyStore

#: 正文侧匹配用的探针长度。更短的片段做 `position()` 几乎必然命中，
#: 于是"随便一句话都会把全部知识召回来"，等于没有筛选。
_MIN_PROBE = 8


def _confirmed_source(item: PendingMessage) -> ColumnElement[bool]:
    knowledge = AgentKnowledgeRow
    return (
        select(ConversationRow.conversation_id)
        .join(MessageRow, MessageRow.conversation_id == ConversationRow.conversation_id)
        .where(
            ConversationRow.conversation_id == knowledge.source_conversation_id,
            ConversationRow.tenant_id == item.tenant_id,
            ConversationRow.channel_type == item.channel_type,
            ConversationRow.channel_instance_id == item.channel_instance_id,
            MessageRow.message_id == knowledge.source_message_id,
            MessageRow.sender_channel_user_id == knowledge.taught_by,
            MessageRow.memory_learning_blocked.is_(False),
        )
        .correlate(knowledge)
        .exists()
        & ~select(EpisodeSourceBlockRow.message_id)
        .where(
            EpisodeSourceBlockRow.tenant_id == item.tenant_id,
            EpisodeSourceBlockRow.message_id.in_(
                (knowledge.source_message_id, knowledge.instruction_message_id)
            ),
            EpisodeSourceBlockRow.reason_code != "record_withdrawn",
        )
        .exists()
    )


class SqlAgentKnowledgeRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def supersede_and_add(self, entry: KnowledgeEntry) -> None:
        async with self._session_factory() as session, session.begin():
            await _save_version(session, entry)

    async def active(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        agent_id: str,
        limit: int = 20,
    ) -> Sequence[KnowledgeEntry]:
        stmt = (
            select(AgentKnowledgeRow)
            .where(
                AgentKnowledgeRow.tenant_id == tenant_id,
                AgentKnowledgeRow.channel_instance_id == channel_instance_id,
                AgentKnowledgeRow.agent_id == agent_id,
                AgentKnowledgeRow.valid_to.is_(None),
            )
            .order_by(AgentKnowledgeRow.valid_from.desc())
            .limit(limit)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return tuple(_to_entry(row) for row in rows)

    async def owned(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        agent_id: str,
        taught_by: str,
        offset: int,
        limit: int,
    ) -> tuple[KnowledgeEntry, ...]:
        statement = (
            select(AgentKnowledgeRow)
            .where(
                AgentKnowledgeRow.tenant_id == tenant_id,
                AgentKnowledgeRow.channel_instance_id == channel_instance_id,
                AgentKnowledgeRow.agent_id == agent_id,
                AgentKnowledgeRow.taught_by == taught_by,
                AgentKnowledgeRow.valid_to.is_(None),
            )
            .order_by(AgentKnowledgeRow.valid_from.desc(), AgentKnowledgeRow.knowledge_id)
            .offset(offset)
            .limit(limit)
        )
        async with self._session_factory() as session:
            return tuple(_to_entry(row) for row in (await session.scalars(statement)).all())

    async def withdraw_owned_quote(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        agent_id: str,
        taught_by: str,
        knowledge_id: str,
    ) -> bool:
        async with self._session_factory.begin() as session:
            row = await session.scalar(
                select(AgentKnowledgeRow)
                .where(
                    AgentKnowledgeRow.tenant_id == tenant_id,
                    AgentKnowledgeRow.channel_instance_id == channel_instance_id,
                    AgentKnowledgeRow.agent_id == agent_id,
                    AgentKnowledgeRow.taught_by == taught_by,
                    AgentKnowledgeRow.knowledge_id == knowledge_id,
                    AgentKnowledgeRow.kind == KnowledgeKind.QUOTE.value,
                    AgentKnowledgeRow.superseded_by_id.is_(None),
                )
                .with_for_update()
            )
            if row is None:
                return False
            if row.valid_to is None:
                row.valid_to = max(row.recorded_at, row.valid_from + timedelta(seconds=1))
                row.consent = Consent.DENIED.value
                row.body = "已撤回"
                row.topic = f"withdrawn:{row.knowledge_id}"
                row.audience_grants = {}
                await SqlMemoryLearningPolicyStore.suppress_raw_sources(
                    session,
                    tenant_id,
                    tuple(
                        source
                        for source in (row.source_message_id, row.instruction_message_id)
                        if source
                    ),
                )
            return True

    async def set_owned_grant(
        self,
        item: PendingMessage,
        *,
        agent_id: str,
        knowledge_id: str,
        audience_conversation_id: str,
        expires_at: datetime | None,
        confirmation_at: datetime | None = None,
    ) -> bool:
        if item.conversation_kind is not ConversationKind.DIRECT:
            return False
        async with self._session_factory.begin() as session:
            row = await session.scalar(
                select(AgentKnowledgeRow)
                .where(
                    AgentKnowledgeRow.tenant_id == item.tenant_id,
                    AgentKnowledgeRow.channel_instance_id == item.channel_instance_id,
                    AgentKnowledgeRow.agent_id == agent_id,
                    AgentKnowledgeRow.taught_by == item.sender_channel_user_id,
                    AgentKnowledgeRow.knowledge_id == knowledge_id,
                    AgentKnowledgeRow.valid_to.is_(None),
                    AgentKnowledgeRow.lock_state != LockState.LOCKED.value,
                    AgentKnowledgeRow.sensitivity.in_(
                        (Sensitivity.PUBLIC.value, Sensitivity.INTERNAL.value)
                    ),
                    _confirmed_source(item),
                )
                .with_for_update()
            )
            if row is None:
                return False
            grants = dict(row.audience_grants)
            previous = grants.get(audience_conversation_id)
            if confirmation_at is not None:
                if previous is not None and previous.get("message_id") == item.message_id:
                    return True
                pending_until = previous.get("pending_until") if previous else None
                requested_at = previous.get("requested_at") if previous else None
                if (
                    not pending_until
                    or not requested_at
                    or not datetime.fromisoformat(requested_at)
                    <= item.occurred_at
                    <= confirmation_at
                    < datetime.fromisoformat(pending_until)
                ):
                    return False
            if expires_at is not None:
                accessible = await session.scalar(
                    select(ConversationRow.conversation_id)
                    .join(MessageRow)
                    .where(
                        ConversationRow.conversation_id == audience_conversation_id,
                        ConversationRow.tenant_id == item.tenant_id,
                        ConversationRow.channel_type == item.channel_type,
                        ConversationRow.channel_instance_id == item.channel_instance_id,
                        MessageRow.sender_channel_user_id == item.sender_channel_user_id,
                    )
                    .limit(1)
                )
                if accessible is None:
                    return False
            sequence = item.channel_sequence if item.channel_sequence is not None else -1
            cursor = (item.occurred_at, sequence, item.message_id)
            if previous is not None:
                last_at, last_message = previous.get("at"), previous.get("message_id")
                last_seq = int(previous.get("sequence") or -1)
                if (
                    last_at
                    and last_message
                    and cursor
                    <= (
                        datetime.fromisoformat(last_at),
                        last_seq,
                        last_message,
                    )
                ):
                    return True
            grants[audience_conversation_id] = {
                "at": item.occurred_at.isoformat(),
                "message_id": item.message_id,
                "sequence": str(sequence),
                "expires_at": expires_at.isoformat() if expires_at is not None else None,
            }
            row.audience_grants = grants
            return True

    async def request_owned_confirmation(
        self, item: PendingMessage, *, agent_id: str, knowledge_id: str, now: datetime
    ) -> None:
        pending_until = item.occurred_at + timedelta(days=1)
        if item.conversation_kind is not ConversationKind.GROUP or not (
            item.occurred_at <= now < pending_until
        ):
            return
        async with self._session_factory.begin() as session:
            row = await session.scalar(
                select(AgentKnowledgeRow)
                .join(ConversationRow, ConversationRow.conversation_id == item.conversation_id)
                .join(MessageRow, MessageRow.conversation_id == ConversationRow.conversation_id)
                .where(
                    AgentKnowledgeRow.knowledge_id == knowledge_id,
                    AgentKnowledgeRow.tenant_id == item.tenant_id,
                    AgentKnowledgeRow.channel_instance_id == item.channel_instance_id,
                    AgentKnowledgeRow.agent_id == agent_id,
                    AgentKnowledgeRow.taught_by == item.sender_channel_user_id,
                    AgentKnowledgeRow.valid_to.is_(None),
                    AgentKnowledgeRow.source_conversation_id != item.conversation_id,
                    AgentKnowledgeRow.lock_state == LockState.CONFIRM.value,
                    AgentKnowledgeRow.sensitivity == Sensitivity.INTERNAL.value,
                    _confirmed_source(item),
                    ConversationRow.tenant_id == item.tenant_id,
                    ConversationRow.channel_type == item.channel_type,
                    ConversationRow.channel_instance_id == item.channel_instance_id,
                    ConversationRow.kind == ConversationKind.GROUP.value,
                    MessageRow.message_id == item.message_id,
                    MessageRow.sender_channel_user_id == item.sender_channel_user_id,
                )
                .with_for_update(of=AgentKnowledgeRow)
            )
            if row is not None and item.conversation_id not in row.audience_grants:
                row.audience_grants = {
                    **row.audience_grants,
                    item.conversation_id: {
                        "requested_at": item.occurred_at.isoformat(),
                        "pending_until": pending_until.isoformat(),
                    },
                }

    async def pending_owned_confirmation(
        self, item: PendingMessage, *, agent_id: str, now: datetime, remind: bool
    ) -> tuple[str, str] | None:
        if item.conversation_kind is not ConversationKind.DIRECT:
            return None
        grants = func.jsonb_each(AgentKnowledgeRow.audience_grants).table_valued(
            "key", "value", joins_implicitly=True
        )
        grant = cast(grants.c.value, JSONB)
        expires = cast(grant["pending_until"].astext, DateTime(timezone=True))
        statement = (
            select(AgentKnowledgeRow, grants.c.key)
            .where(
                AgentKnowledgeRow.tenant_id == item.tenant_id,
                AgentKnowledgeRow.channel_instance_id == item.channel_instance_id,
                AgentKnowledgeRow.agent_id == agent_id,
                AgentKnowledgeRow.taught_by == item.sender_channel_user_id,
                AgentKnowledgeRow.valid_to.is_(None),
                AgentKnowledgeRow.lock_state == LockState.CONFIRM.value,
                AgentKnowledgeRow.sensitivity == Sensitivity.INTERNAL.value,
                _confirmed_source(item),
                expires > now,
                cast(grant["requested_at"].astext, DateTime(timezone=True)) <= item.occurred_at,
            )
            .order_by(expires, AgentKnowledgeRow.knowledge_id, grants.c.key)
            .limit(1)
        )
        if remind:
            prompt = grant["prompt_message_id"].astext
            statement = statement.where(or_(prompt.is_(None), prompt == item.message_id))
            statement = statement.with_for_update(of=AgentKnowledgeRow)
        async with self._session_factory.begin() as session:
            result = (await session.execute(statement)).first()
            if result is None:
                return None
            row, audience = result
            current = row.audience_grants.get(audience, {})
            pending_until = current.get("pending_until")
            if not pending_until or now >= datetime.fromisoformat(pending_until):
                return None
            if remind:
                if current.get("prompt_message_id") not in (None, item.message_id):
                    return None
                row.audience_grants = {
                    **row.audience_grants,
                    audience: {**current, "prompt_message_id": item.message_id},
                }
            return row.knowledge_id, str(audience)

    @staticmethod
    async def outbound_sources(
        session: AsyncSession,
        *,
        tenant_id: str,
        channel_instance_id: str,
        conversation_id: str,
        requester: str,
        direct: bool,
        now: datetime,
        knowledge_ids: set[str],
        require_specific_grants: bool,
    ) -> tuple[str, ...] | None:
        records = (
            await session.scalars(
                select(AgentKnowledgeRow).where(
                    AgentKnowledgeRow.tenant_id == tenant_id,
                    AgentKnowledgeRow.channel_instance_id == channel_instance_id,
                    AgentKnowledgeRow.knowledge_id.in_(knowledge_ids),
                    AgentKnowledgeRow.valid_to.is_(None),
                )
            )
        ).all()
        if {row.knowledge_id for row in records} != knowledge_ids:
            return None
        sources: set[str] = set()
        for row in records:
            if not visible_for_audience(
                _to_entry(row),
                direct=direct,
                conversation_id=conversation_id,
                requester=requester,
                now=now,
                require_specific_grants=require_specific_grants,
            ).usable:
                return None
            sources.add(row.source_message_id)
            if row.instruction_message_id:
                sources.add(row.instruction_message_id)
        return tuple(sources)

    async def fact_sources(
        self, item: PendingMessage, *, agent_id: str
    ) -> tuple[tuple[KnowledgeEntry, str], ...]:
        statement = (
            select(AgentKnowledgeRow, MessageRow.content)
            .join(MessageRow, MessageRow.message_id == AgentKnowledgeRow.instruction_message_id)
            .where(
                AgentKnowledgeRow.tenant_id == item.tenant_id,
                AgentKnowledgeRow.channel_instance_id == item.channel_instance_id,
                AgentKnowledgeRow.agent_id == agent_id,
                AgentKnowledgeRow.taught_by == item.sender_channel_user_id,
                AgentKnowledgeRow.source_conversation_id == item.conversation_id,
                AgentKnowledgeRow.source_message_id == item.message_id,
                AgentKnowledgeRow.valid_to.is_(None),
                MessageRow.conversation_id == item.conversation_id,
                MessageRow.sender_channel_user_id == item.sender_channel_user_id,
                MessageRow.memory_learning_blocked.is_(False),
                ~select(EpisodeSourceBlockRow.message_id)
                .where(EpisodeSourceBlockRow.message_id == MessageRow.message_id)
                .exists(),
            )
        )
        async with self._session_factory() as session:
            return tuple(
                (_to_entry(row), text_of(content) or "")
                for row, content in (await session.execute(statement)).all()
            )

    async def matching(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        agent_id: str,
        text: str,
        limit: int = 5,
    ) -> Sequence[KnowledgeEntry]:
        needle = (text or "").strip()
        if not needle:
            return ()
        probes = (
            [needle[i : i + _MIN_PROBE] for i in range(0, len(needle) - _MIN_PROBE + 1, _MIN_PROBE)]
            if len(needle) >= _MIN_PROBE
            else []
        )
        stmt = (
            select(AgentKnowledgeRow)
            .where(
                AgentKnowledgeRow.tenant_id == tenant_id,
                AgentKnowledgeRow.channel_instance_id == channel_instance_id,
                AgentKnowledgeRow.agent_id == agent_id,
                AgentKnowledgeRow.valid_to.is_(None),
                or_(
                    func.strpos(needle, AgentKnowledgeRow.topic) > 0,
                    # 用户问"那段你还记得吗"时只会说话题的头几个字，
                    # 完整话题不可能出现在问句里。取前 4 字做前缀命中。
                    func.strpos(needle, func.substr(AgentKnowledgeRow.topic, 1, 4)) > 0,
                    *(func.strpos(AgentKnowledgeRow.body, probe) > 0 for probe in probes),
                ),
            )
            .order_by(AgentKnowledgeRow.valid_from.desc())
            .limit(limit)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return tuple(_to_entry(row) for row in rows)

    async def set_lock(
        self,
        *,
        knowledge_id: str,
        lock_state: LockState,
        consent: Consent,
    ) -> None:
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(AgentKnowledgeRow)
                .where(AgentKnowledgeRow.knowledge_id == knowledge_id)
                .values(lock_state=LockState(lock_state).value, consent=Consent(consent).value)
            )

    async def forget_by_source(self, *, tenant_id: str, source_message_id: str) -> int:
        """遗忘打墓碑（``valid_to``），不物理删：版本链还要能回溯改口历史。"""
        async with self._session_factory() as session, session.begin():
            rows = (
                (
                    await session.execute(
                        select(AgentKnowledgeRow)
                        .where(
                            AgentKnowledgeRow.tenant_id == tenant_id,
                            or_(
                                AgentKnowledgeRow.source_message_id == source_message_id,
                                AgentKnowledgeRow.instruction_message_id == source_message_id,
                            ),
                            AgentKnowledgeRow.valid_to.is_(None),
                        )
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                row.valid_to = max(row.valid_from + timedelta(seconds=1), row.recorded_at)
            return len(rows)

    @staticmethod
    async def fence_sources(
        session: AsyncSession, tenant_id: str, source_ids: Sequence[str]
    ) -> None:
        if not source_ids:
            return
        await session.execute(
            update(AgentKnowledgeRow)
            .where(
                AgentKnowledgeRow.tenant_id == tenant_id,
                AgentKnowledgeRow.valid_to.is_(None),
                or_(
                    AgentKnowledgeRow.source_message_id.in_(source_ids),
                    AgentKnowledgeRow.instruction_message_id.in_(source_ids),
                ),
            )
            .values(
                valid_to=func.greatest(
                    func.now(), AgentKnowledgeRow.valid_from + timedelta(seconds=1)
                )
            )
        )
        await session.execute(
            delete(PendingTeachingRow).where(
                PendingTeachingRow.tenant_id == tenant_id,
                PendingTeachingRow.message_id.in_(source_ids),
            )
        )


class SqlPendingTeachingStore:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        agent_id: str,
        verify_sources: bool = False,
        source_learning_gate: Callable[[AsyncSession, str, str], Awaitable[bool]] | None = None,
    ) -> None:
        self._sessions = session_factory
        self._agent = agent_id
        self._verify_sources = verify_sources
        self._source_learning_gate = source_learning_gate

    async def resolve_quote(
        self,
        scope: tuple[str, str, str, str],
        *,
        quoting_message_id: str,
        quoted_message_id: str | None,
        quoted_text: str,
    ) -> tuple[str, str] | None:
        _, _, conversation, sender = scope
        seq = func.coalesce(MessageRow.channel_sequence, -1)
        owned = (
            MessageRow.conversation_id == conversation,
            MessageRow.sender_channel_user_id == sender,
        )
        async with self._sessions() as session:
            anchor = (
                await session.execute(
                    select(MessageRow.occurred_at, seq).where(
                        *owned, MessageRow.message_id == quoting_message_id
                    )
                )
            ).one_or_none()
            if anchor is None:
                return None
            query = select(MessageRow.message_id, MessageRow.content).where(
                *owned,
                tuple_(MessageRow.occurred_at, seq, MessageRow.message_id)
                < tuple_(anchor[0], anchor[1], quoting_message_id),
            )
            if quoted_message_id:
                query = query.where(MessageRow.message_id == quoted_message_id)
            # Include retired messages in matching so an identical live copy cannot
            # replace the quoted source. capture() checks eligibility under a lock.
            matches = await session.stream(query.execution_options(yield_per=100))
            match = None
            try:
                async for row in matches:
                    body = text_of(row.content)
                    if body is None or (quoted_text and body != quoted_text):
                        continue
                    if match is not None:
                        return None
                    match = (row.message_id, body)
            finally:
                await matches.close()
            return match

    def _scope(self, scope: tuple[str, str, str, str]) -> dict[str, str]:
        tenant, instance, conversation, sender = scope
        return {
            "tenant_id": tenant,
            "channel_instance_id": instance,
            "agent_id": self._agent,
            "conversation_id": conversation,
            "taught_by": sender,
        }

    async def begin(
        self,
        scope: tuple[str, str, str, str],
        *,
        kind: KnowledgeKind,
        message_id: str,
        opened_at: datetime,
        expires_at: datetime,
    ) -> None:
        keys = self._scope(scope)
        async with self._sessions.begin() as session:
            await _lock_teaching(session, "nexus.teaching_scope", scope)
            if not await self._sources_available(session, scope, (message_id,)):
                return
            recorded = await session.scalar(
                select(AgentKnowledgeRow.knowledge_id)
                .where(
                    AgentKnowledgeRow.tenant_id == keys["tenant_id"],
                    AgentKnowledgeRow.channel_instance_id == keys["channel_instance_id"],
                    AgentKnowledgeRow.agent_id == self._agent,
                    AgentKnowledgeRow.taught_by == keys["taught_by"],
                    AgentKnowledgeRow.instruction_message_id == message_id,
                )
                .limit(1)
            )
            if recorded is not None:
                return
            stmt = insert(PendingTeachingRow).values(
                **keys,
                message_id=message_id,
                kind=kind.value,
                opened_at=opened_at,
                expires_at=expires_at,
            )
            await session.execute(stmt.on_conflict_do_nothing())

    async def pending(
        self, scope: tuple[str, str, str, str], *, at: datetime, instruction_id: str | None = None
    ) -> tuple[KnowledgeKind, str] | None:
        stmt = (
            select(PendingTeachingRow)
            .filter_by(**self._scope(scope))
            .where(PendingTeachingRow.opened_at <= at, PendingTeachingRow.expires_at >= at)
        )
        if instruction_id is not None:
            stmt = stmt.where(PendingTeachingRow.message_id == instruction_id)
        async with self._sessions() as session:
            rows = (await session.scalars(stmt.limit(2))).all()
            if len(rows) != 1:
                return None
            row = rows[0]
            return KnowledgeKind(row.kind), row.message_id

    async def capture(
        self,
        entry: KnowledgeEntry,
        *,
        pending_message_id: str | None,
        require_unique_pending: bool = False,
    ) -> KnowledgeEntry | None:
        scope = (
            entry.tenant_id,
            entry.channel_instance_id,
            entry.source_conversation_id,
            entry.taught_by,
        )
        keys = self._scope(scope)
        async with self._sessions.begin() as session:
            await _lock_teaching(session, "nexus.teaching_scope", scope)
            if not await self._sources_available(
                session, scope, (entry.source_message_id, entry.instruction_message_id or "")
            ):
                return None
            await _lock_teaching(
                session,
                "nexus.teaching_topic",
                (entry.tenant_id, entry.channel_instance_id, entry.agent_id, entry.topic),
            )
            existing = await session.scalar(
                select(AgentKnowledgeRow)
                .where(
                    AgentKnowledgeRow.tenant_id == entry.tenant_id,
                    AgentKnowledgeRow.channel_instance_id == entry.channel_instance_id,
                    AgentKnowledgeRow.agent_id == entry.agent_id,
                    AgentKnowledgeRow.taught_by == entry.taught_by,
                    AgentKnowledgeRow.source_message_id == entry.source_message_id,
                    AgentKnowledgeRow.topic == entry.topic,
                )
                .order_by(AgentKnowledgeRow.version.desc())
                .limit(1)
            )
            if existing is not None:
                return _to_entry(existing) if existing.valid_to is None else None
            instruction = pending_message_id or entry.instruction_message_id
            pending = (
                await session.get(
                    PendingTeachingRow, {**keys, "message_id": instruction}, with_for_update=True
                )
                if instruction
                else None
            )
            if pending_message_id is not None and (
                pending is None or not pending.opened_at <= entry.valid_from <= pending.expires_at
            ):
                return None
            if require_unique_pending:
                another = await session.scalar(
                    select(PendingTeachingRow.message_id)
                    .filter_by(**keys)
                    .where(
                        PendingTeachingRow.message_id != pending_message_id,
                        PendingTeachingRow.opened_at <= entry.valid_from,
                        PendingTeachingRow.expires_at >= entry.valid_from,
                    )
                    .limit(1)
                )
                if another is not None:
                    return None
            if pending is not None and pending.opened_at <= entry.valid_from:
                await session.delete(pending)
            return await _save_version(session, entry)

    async def _sources_available(
        self, session: AsyncSession, scope: tuple[str, str, str, str], source_ids: Sequence[str]
    ) -> bool:
        if not self._verify_sources:
            return True
        tenant, _, conversation, sender = scope
        ids = sorted(set(source_ids))
        locked = await session.scalars(
            select(MessageRow.message_id)
            .where(
                MessageRow.message_id.in_(ids),
                MessageRow.conversation_id == conversation,
                MessageRow.sender_channel_user_id == sender,
                MessageRow.memory_learning_blocked.is_(False),
            )
            .order_by(MessageRow.message_id)
            .with_for_update(read=True)
        )
        if locked.all() != ids:
            return False
        if self._source_learning_gate is not None:
            for message_id in ids:
                if not await self._source_learning_gate(session, tenant, message_id):
                    return False
        retired = await session.scalar(
            select(EpisodeSourceBlockRow.message_id)
            .where(
                EpisodeSourceBlockRow.tenant_id == tenant,
                EpisodeSourceBlockRow.message_id.in_(ids),
            )
            .limit(1)
        )
        return retired is None


async def _lock_teaching(
    session: AsyncSession, namespace: str, scope: tuple[str, str, str, str]
) -> None:
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtext(namespace), func.hashtext(repr(scope))))
    )


async def _save_version(session: AsyncSession, entry: KnowledgeEntry) -> KnowledgeEntry:
    previous = await _lock_previous(session, entry)
    if previous is not None:
        previous.valid_to = max(entry.valid_from, previous.valid_from + timedelta(seconds=1))
        previous.superseded_by_id = entry.knowledge_id
        entry = replace(entry, version=max(entry.version, previous.version + 1))
        await session.flush()
    session.add(_to_row(entry))
    return entry


async def _lock_previous(session: AsyncSession, entry: KnowledgeEntry) -> AgentKnowledgeRow | None:
    result = await session.execute(
        select(AgentKnowledgeRow)
        .where(
            AgentKnowledgeRow.tenant_id == entry.tenant_id,
            AgentKnowledgeRow.channel_instance_id == entry.channel_instance_id,
            AgentKnowledgeRow.agent_id == entry.agent_id,
            AgentKnowledgeRow.topic == entry.topic,
            AgentKnowledgeRow.valid_to.is_(None),
        )
        .with_for_update()
    )
    return result.scalars().first()


def _to_row(entry: KnowledgeEntry) -> AgentKnowledgeRow:
    return AgentKnowledgeRow(
        knowledge_id=entry.knowledge_id,
        tenant_id=entry.tenant_id,
        channel_instance_id=entry.channel_instance_id,
        agent_id=entry.agent_id,
        topic=entry.topic,
        kind=KnowledgeKind(entry.kind).value,
        body=entry.body,
        sensitivity=Sensitivity(entry.sensitivity).value,
        sensitivity_source=SensitivitySource(entry.sensitivity_source).value,
        lock_state=LockState(entry.lock_state).value,
        consent=Consent(entry.consent).value,
        taught_by=entry.taught_by,
        source_message_id=entry.source_message_id,
        source_conversation_id=entry.source_conversation_id,
        instruction_message_id=entry.instruction_message_id,
        version=entry.version,
        valid_from=entry.valid_from,
        valid_to=entry.valid_to,
    )


def _to_entry(row: AgentKnowledgeRow) -> KnowledgeEntry:
    return KnowledgeEntry(
        tenant_id=row.tenant_id,
        channel_instance_id=row.channel_instance_id,
        agent_id=row.agent_id,
        knowledge_id=row.knowledge_id,
        topic=row.topic,
        kind=KnowledgeKind(row.kind),
        body=row.body,
        sensitivity=Sensitivity(row.sensitivity),
        sensitivity_source=SensitivitySource(row.sensitivity_source),
        lock_state=LockState(row.lock_state),
        consent=Consent(row.consent),
        taught_by=row.taught_by,
        source_message_id=row.source_message_id,
        source_conversation_id=row.source_conversation_id,
        instruction_message_id=row.instruction_message_id,
        version=row.version,
        valid_from=row.valid_from,
        valid_to=row.valid_to,
        audience_grants=tuple(
            (scope, datetime.fromisoformat(expires_at))
            for scope, grant in row.audience_grants.items()
            if (expires_at := grant.get("expires_at"))
        ),
    )
