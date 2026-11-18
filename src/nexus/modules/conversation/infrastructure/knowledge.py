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

from collections.abc import Sequence
from datetime import timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.domain.knowledge import (
    Consent,
    KnowledgeEntry,
    KnowledgeKind,
    LockState,
    Sensitivity,
    SensitivitySource,
)
from nexus.modules.conversation.infrastructure.models import AgentKnowledgeRow

#: 正文侧匹配用的探针长度。更短的片段做 `position()` 几乎必然命中，
#: 于是"随便一句话都会把全部知识召回来"，等于没有筛选。
_MIN_PROBE = 8


class SqlAgentKnowledgeRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def supersede_and_add(self, entry: KnowledgeEntry) -> None:
        async with self._session_factory() as session, session.begin():
            previous = await _lock_previous(session, entry)
            if previous is not None:
                previous.valid_to = max(
                    entry.valid_from, previous.valid_from + timedelta(seconds=1)
                )
                previous.superseded_by_id = entry.knowledge_id
                await session.flush()
            session.add(_to_row(entry))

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
                            AgentKnowledgeRow.source_message_id == source_message_id,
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
        version=row.version,
        valid_from=row.valid_from,
        valid_to=row.valid_to,
    )
