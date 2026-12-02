"""接触时间线的 PostgreSQL 实现（C1）。

写入是**增量 upsert**：同一个人同一个会话只留一行，"第一次见"永远保留第一次
那条消息的原文与时间。读取按 ``first_seen_at`` 倒序——用户问的是"最近"。

为什么不从 ``messages`` 现算：``first_seen_at`` 必须是稳定值（消息被遗忘后会
漂移），而且消息表一年后就是几十万行、每次问"最近认识谁"都要全表扫。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.content import text_of
from nexus.modules.conversation.domain.encounter import Encounter, IntroKind
from nexus.modules.conversation.domain.mind import Relationship, parse_appraisal
from nexus.modules.conversation.domain.social import confirmed_relationship
from nexus.modules.conversation.infrastructure.models import (
    ConversationRow,
    EpisodeSourceBlockRow,
    MessageRow,
    PersonEncounterRow,
    PersonSummaryRow,
    SocialDeliveryRow,
    SocialDeliverySourceRow,
)


@dataclass(frozen=True, slots=True)
class GroupInteraction:
    relationship: Relationship
    topic: str = ""
    source_id: str = ""


_GROUP_TOPICS = ("桌游", "咖啡", "电影", "音乐", "美食", "游戏", "旅行")


class DisplayNames(Protocol):
    """身份模块提供的批量显示名查询（组合根注入，避免跨模块读表）。"""

    async def names(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        channel_user_ids: Sequence[str],
    ) -> dict[str, str]: ...


class SqlPersonEncounterRepository:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        display_names: DisplayNames | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._display_names = display_names

    async def touch(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        subject_channel_user_id: str,
        conversation_id: str,
        message_id: str,
        occurred_at: datetime,
        quote: str,
        intro_kind: IntroKind,
    ) -> None:
        """记录一次接触。已存在则只推进 ``last_seen_at`` 与计数。"""
        stmt = (
            pg_insert(PersonEncounterRow)
            .values(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                subject_channel_user_id=subject_channel_user_id,
                conversation_id=conversation_id,
                first_seen_at=occurred_at,
                last_seen_at=occurred_at,
                message_count=1,
                first_message_id=message_id,
                first_quote=quote[:200],
                intro_kind=IntroKind(intro_kind).value,
            )
            .on_conflict_do_update(
                constraint="person_encounters_pkey",
                set_={
                    # 只前进，不后退：乱序补采的老消息不该把"最近见过"往回拨。
                    "last_seen_at": text(
                        "GREATEST(person_encounters.last_seen_at, EXCLUDED.last_seen_at)"
                    ),
                    "message_count": PersonEncounterRow.message_count + 1,
                },
            )
        )
        async with self._session_factory() as session, session.begin():
            await session.execute(stmt)

    async def recent(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        since: datetime,
        limit: int,
        exclude_user_ids: Sequence[str] = (),
    ) -> Sequence[Encounter]:
        """最近打过交道的**人**，按最后一次说话倒序。

        **必须按人去重**：``person_encounters`` 的主键含 ``conversation_id``，
        同一个人在每个群/私聊各有一行（实测 26 行里 ``wxid_zmc0nknlz49h22``
        占 5 行）。不去重就有两个后果，2026-11-25 都真实发生了：

        1. 一个活跃的人能把名录名额占满，别的人根本进不来；
        2. 排序键用 ``first_seen_at``（"最近新认识"）时，聊了一个月的老熟人
           永远排不进前 8 —— 私聊问「你现在都认识谁」，她答"茶云和羊驼我
           真没印象"，而 20 分钟前她刚说过"茶云啊，西安桌游认识的"。

        所以排序键改成 ``last_seen_at``（"最近还在说话"），并先按人聚合再截断。
        """
        if limit <= 0:
            return ()
        excluded = [item for item in exclude_user_ids if item]
        person_filter = [
            PersonEncounterRow.tenant_id == tenant_id,
            PersonEncounterRow.channel_instance_id == channel_instance_id,
            PersonEncounterRow.first_seen_at >= since,
        ]
        if excluded:
            person_filter.append(PersonEncounterRow.subject_channel_user_id.not_in(excluded))

        # 第一步：按人聚合，挑出"最近打交道"的 N 个人。
        summary = (
            select(
                PersonEncounterRow.subject_channel_user_id.label("subject"),
                func.min(PersonEncounterRow.first_seen_at).label("first_seen_at"),
                func.max(PersonEncounterRow.last_seen_at).label("last_seen_at"),
                func.sum(PersonEncounterRow.message_count).label("message_count"),
            )
            .where(*person_filter)
            .group_by(PersonEncounterRow.subject_channel_user_id)
            .order_by(func.max(PersonEncounterRow.last_seen_at).desc())
            .limit(limit)
        )
        async with self._session_factory() as session:
            chosen = (await session.execute(summary)).all()
            if not chosen:
                return ()
            subjects = [str(row.subject) for row in chosen]
            # 第二步：每人取**最早**那一行作为"第一次见"的上下文（在哪认识的）。
            detail = (
                select(
                    PersonEncounterRow.conversation_id,
                    PersonEncounterRow.subject_channel_user_id,
                    PersonEncounterRow.first_seen_at,
                    PersonEncounterRow.first_message_id,
                    PersonEncounterRow.first_quote,
                    PersonEncounterRow.intro_kind,
                    ConversationRow.display_name,
                    ConversationRow.title,
                    ConversationRow.kind,
                )
                .join(
                    ConversationRow,
                    ConversationRow.conversation_id == PersonEncounterRow.conversation_id,
                )
                .where(*person_filter, PersonEncounterRow.subject_channel_user_id.in_(subjects))
                .distinct(PersonEncounterRow.subject_channel_user_id)
                .order_by(
                    PersonEncounterRow.subject_channel_user_id,
                    PersonEncounterRow.first_seen_at.asc(),
                )
            )
            rows = (await session.execute(detail)).all()

        names: dict[str, str] = {}
        if self._display_names is not None and rows:
            names = await self._display_names.names(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_ids=[str(row.subject_channel_user_id) for row in rows],
            )

        stats = {str(row.subject): row for row in chosen}
        ordered = sorted(
            rows,
            key=lambda row: stats[str(row.subject_channel_user_id)].last_seen_at,
            reverse=True,
        )
        return tuple(
            Encounter(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                subject_channel_user_id=str(row.subject_channel_user_id),
                conversation_id=str(row.conversation_id),
                first_seen_at=stats[str(row.subject_channel_user_id)].first_seen_at,
                last_seen_at=stats[str(row.subject_channel_user_id)].last_seen_at,
                message_count=int(stats[str(row.subject_channel_user_id)].message_count),
                first_message_id=str(row.first_message_id),
                first_quote=str(row.first_quote or ""),
                intro_kind=IntroKind(row.intro_kind),
                conversation_name=str(row.display_name or row.title or ""),
                conversation_kind=str(row.kind),
                subject_display_name=names.get(str(row.subject_channel_user_id), ""),
            )
            for row in ordered
        )

    async def group_interactions(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        conversation_id: str,
        agent_id: str,
        now: datetime,
    ) -> dict[str, GroupInteraction]:
        if not agent_id:
            return {}
        d = SocialDeliveryRow
        blocked = (
            select(SocialDeliverySourceRow.message_id)
            .join(
                EpisodeSourceBlockRow,
                EpisodeSourceBlockRow.message_id == SocialDeliverySourceRow.message_id,
            )
            .where(SocialDeliverySourceRow.response_id == d.response_id)
            .exists()
        )
        stmt = (
            select(d.user_id, d.delivered_at, d.appraisal, d.source_message_id, MessageRow.content)
            .join(MessageRow, MessageRow.message_id == d.source_message_id)
            .where(
                d.tenant_id == tenant_id,
                d.channel_instance_id == channel_instance_id,
                d.conversation_id == conversation_id,
                d.agent_id == agent_id,
                d.user_id != agent_id,
                d.status == "delivered",
                d.track_relationship.is_(True),
                d.delivered_at <= now,
                MessageRow.conversation_id == conversation_id,
                MessageRow.sender_channel_user_id == d.user_id,
                ~blocked,
                ~select(EpisodeSourceBlockRow.message_id)
                .where(EpisodeSourceBlockRow.message_id == d.source_message_id)
                .exists(),
            )
            .order_by(d.delivered_at, d.response_id)
        )
        result: dict[str, GroupInteraction] = {}
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()
        for user_id, delivered_at, appraisal, source_id, content in rows:
            parts = content.get("parts") or ()
            if any(
                isinstance(part, dict) and part.get("event") == "message.patted" for part in parts
            ):
                continue
            previous = result.get(user_id, GroupInteraction(Relationship()))
            relation = confirmed_relationship(
                previous.relationship, appraisal=parse_appraisal(appraisal), at=delivered_at
            )
            source_text = text_of(content) or ""
            topic = next((label for label in _GROUP_TOPICS if label in source_text), "")
            if topic and relation.warmth > previous.relationship.warmth:
                result[user_id] = GroupInteraction(relation, topic, source_id)
            else:
                result[user_id] = GroupInteraction(relation, previous.topic, previous.source_id)
        return result

    async def group_names(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        conversation_id: str,
        limit: int,
        subjects: Sequence[str] | None = None,
        excluded: Sequence[str] = (),
    ) -> tuple[tuple[str, str], ...]:
        """Read names backed by contact in this group, ranked by familiarity."""
        if self._display_names is None or limit <= 0:
            return ()
        stmt = select(PersonEncounterRow.subject_channel_user_id).where(
            PersonEncounterRow.tenant_id == tenant_id,
            PersonEncounterRow.channel_instance_id == channel_instance_id,
            PersonEncounterRow.conversation_id == conversation_id,
            PersonEncounterRow.subject_channel_user_id.not_in(excluded),
        )
        if subjects is not None:
            stmt = stmt.where(PersonEncounterRow.subject_channel_user_id.in_(subjects))
        stmt = stmt.order_by(
            PersonEncounterRow.message_count.desc(),
            PersonEncounterRow.last_seen_at.desc(),
            PersonEncounterRow.subject_channel_user_id,
        ).limit(limit)
        async with self._session_factory() as session:
            ids = tuple((await session.scalars(stmt)).all())
        if not ids:
            return ()
        names = await self._display_names.names(
            tenant_id=tenant_id, channel_instance_id=channel_instance_id, channel_user_ids=ids
        )
        return tuple((item, names.get(item, "")) for item in ids)

    async def lookup(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        subject_channel_user_ids: Sequence[str],
    ) -> Sequence[Encounter]:
        """按人查接触记录（每人一行、取最早那条作"第一次见"的上下文）。

        为什么需要它：``recent()`` 是"最近 N 个人"的窗口，用它反查一个**很久
        没说话**的人会查不到——``who_is`` 就会答"不认识"，尽管库里明明有他。
        这里按 id 直接取，窗口不参与判断。
        """
        ids = [item for item in subject_channel_user_ids if item]
        if not ids:
            return ()
        stmt = (
            select(
                PersonEncounterRow.conversation_id,
                PersonEncounterRow.subject_channel_user_id,
                PersonEncounterRow.first_seen_at,
                PersonEncounterRow.last_seen_at,
                PersonEncounterRow.message_count,
                PersonEncounterRow.first_message_id,
                PersonEncounterRow.first_quote,
                PersonEncounterRow.intro_kind,
                ConversationRow.display_name,
                ConversationRow.title,
                ConversationRow.kind,
            )
            .join(
                ConversationRow,
                ConversationRow.conversation_id == PersonEncounterRow.conversation_id,
            )
            .where(
                PersonEncounterRow.tenant_id == tenant_id,
                PersonEncounterRow.channel_instance_id == channel_instance_id,
                PersonEncounterRow.subject_channel_user_id.in_(ids),
            )
            .distinct(PersonEncounterRow.subject_channel_user_id)
            .order_by(
                PersonEncounterRow.subject_channel_user_id,
                PersonEncounterRow.first_seen_at.asc(),
            )
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()

        names: dict[str, str] = {}
        if self._display_names is not None and rows:
            names = await self._display_names.names(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_ids=[str(row.subject_channel_user_id) for row in rows],
            )

        return tuple(
            Encounter(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                subject_channel_user_id=str(row.subject_channel_user_id),
                conversation_id=str(row.conversation_id),
                first_seen_at=row.first_seen_at,
                last_seen_at=row.last_seen_at,
                message_count=int(row.message_count),
                first_message_id=str(row.first_message_id),
                first_quote=str(row.first_quote or ""),
                intro_kind=IntroKind(row.intro_kind),
                conversation_name=str(row.display_name or row.title or ""),
                conversation_kind=str(row.kind),
                subject_display_name=names.get(str(row.subject_channel_user_id), ""),
            )
            for row in rows
        )

    async def purge(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        subject_channel_user_id: str,
    ) -> int:
        """遗忘某个人的时候把接触记录一起清掉，否则"忘了"还能被 `encounters` 召回。"""
        from sqlalchemy import delete

        stmt = (
            delete(PersonEncounterRow)
            .where(
                PersonEncounterRow.tenant_id == tenant_id,
                PersonEncounterRow.channel_instance_id == channel_instance_id,
                PersonEncounterRow.subject_channel_user_id == subject_channel_user_id,
            )
            .returning(PersonEncounterRow.subject_channel_user_id)
        )
        async with self._session_factory() as session, session.begin():
            removed = (await session.execute(stmt)).all()
        return len(removed)


class SqlPersonSummaryRepository:
    """熟人册的读路径：只读**投影** ``person_summaries``。

    接口与 ``SqlPersonEncounterRepository`` 的读方法一致（``recent`` /
    ``lookup``），所以 ``EncounterTracker`` 换实现就对；写仍然走事件表 +
    ``refresh()``。

    投影坏了怎么办：``recent`` 读不到人时**不静默返回空**——空名单会让
    "问她都认识谁"变成"一个都不认识"，比慢一点糟得多。由
    ``scripts/rebuild_person_summaries.py --check`` 发现并重建。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        display_names: DisplayNames | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._display_names = display_names

    async def refresh(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        subject_channel_user_id: str,
        at: datetime,
    ) -> None:
        """按事件表重算**一个人**的聚合。调用方负责吞异常。"""
        person = (
            PersonSummaryRow.tenant_id == tenant_id,
            PersonSummaryRow.channel_instance_id == channel_instance_id,
            PersonSummaryRow.subject_channel_user_id == subject_channel_user_id,
        )
        async with self._session_factory() as session, session.begin():
            earliest = (
                await session.execute(
                    select(
                        PersonEncounterRow.conversation_id,
                        PersonEncounterRow.first_seen_at,
                        PersonEncounterRow.first_message_id,
                        PersonEncounterRow.first_quote,
                        PersonEncounterRow.intro_kind,
                    )
                    .where(
                        PersonEncounterRow.tenant_id == tenant_id,
                        PersonEncounterRow.channel_instance_id == channel_instance_id,
                        PersonEncounterRow.subject_channel_user_id == subject_channel_user_id,
                    )
                    .order_by(PersonEncounterRow.first_seen_at.asc())
                    .limit(1)
                )
            ).first()
            if earliest is None:
                await session.execute(delete(PersonSummaryRow).where(*person))
                return
            aggregate = (
                await session.execute(
                    select(
                        func.max(PersonEncounterRow.last_seen_at),
                        func.sum(PersonEncounterRow.message_count),
                    ).where(
                        PersonEncounterRow.tenant_id == tenant_id,
                        PersonEncounterRow.channel_instance_id == channel_instance_id,
                        PersonEncounterRow.subject_channel_user_id == subject_channel_user_id,
                    )
                )
            ).one()
            values = {
                "tenant_id": tenant_id,
                "channel_instance_id": channel_instance_id,
                "subject_channel_user_id": subject_channel_user_id,
                "first_conversation_id": str(earliest.conversation_id),
                "first_seen_at": earliest.first_seen_at,
                "last_seen_at": aggregate[0],
                "message_count": int(aggregate[1] or 0),
                "first_message_id": str(earliest.first_message_id),
                "first_quote": str(earliest.first_quote or ""),
                "intro_kind": str(earliest.intro_kind),
                "rebuilt_at": at,
            }
            await session.execute(
                pg_insert(PersonSummaryRow)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=[
                        PersonSummaryRow.tenant_id,
                        PersonSummaryRow.channel_instance_id,
                        PersonSummaryRow.subject_channel_user_id,
                    ],
                    set_={
                        key: value
                        for key, value in values.items()
                        if key
                        not in {
                            "tenant_id",
                            "channel_instance_id",
                            "subject_channel_user_id",
                        }
                    },
                )
            )

    async def recent(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        since: datetime,
        limit: int,
        exclude_user_ids: Sequence[str] = (),
    ) -> Sequence[Encounter]:
        if limit <= 0:
            return ()
        stmt = (
            select(
                PersonSummaryRow.subject_channel_user_id,
                PersonSummaryRow.first_conversation_id,
                PersonSummaryRow.first_seen_at,
                PersonSummaryRow.last_seen_at,
                PersonSummaryRow.message_count,
                PersonSummaryRow.first_message_id,
                PersonSummaryRow.first_quote,
                PersonSummaryRow.intro_kind,
                ConversationRow.display_name,
                ConversationRow.title,
                ConversationRow.kind,
            )
            .join(
                ConversationRow,
                ConversationRow.conversation_id == PersonSummaryRow.first_conversation_id,
            )
            .where(
                PersonSummaryRow.tenant_id == tenant_id,
                PersonSummaryRow.channel_instance_id == channel_instance_id,
                PersonSummaryRow.first_seen_at >= since,
            )
            .order_by(PersonSummaryRow.last_seen_at.desc())
            .limit(limit)
        )
        excluded = [item for item in exclude_user_ids if item]
        if excluded:
            stmt = stmt.where(PersonSummaryRow.subject_channel_user_id.not_in(excluded))
        return await self._to_encounters(tenant_id, channel_instance_id, stmt)

    async def lookup(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        subject_channel_user_ids: Sequence[str],
    ) -> Sequence[Encounter]:
        ids = [item for item in subject_channel_user_ids if item]
        if not ids:
            return ()
        stmt = (
            select(
                PersonSummaryRow.subject_channel_user_id,
                PersonSummaryRow.first_conversation_id,
                PersonSummaryRow.first_seen_at,
                PersonSummaryRow.last_seen_at,
                PersonSummaryRow.message_count,
                PersonSummaryRow.first_message_id,
                PersonSummaryRow.first_quote,
                PersonSummaryRow.intro_kind,
                ConversationRow.display_name,
                ConversationRow.title,
                ConversationRow.kind,
            )
            .join(
                ConversationRow,
                ConversationRow.conversation_id == PersonSummaryRow.first_conversation_id,
            )
            .where(
                PersonSummaryRow.tenant_id == tenant_id,
                PersonSummaryRow.channel_instance_id == channel_instance_id,
                PersonSummaryRow.subject_channel_user_id.in_(ids),
            )
        )
        return await self._to_encounters(tenant_id, channel_instance_id, stmt)

    async def _to_encounters(
        self,
        tenant_id: str,
        channel_instance_id: str,
        stmt: Any,
    ) -> tuple[Encounter, ...]:
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()
        names: dict[str, str] = {}
        if self._display_names is not None and rows:
            names = await self._display_names.names(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_ids=[str(row.subject_channel_user_id) for row in rows],
            )
        return tuple(
            Encounter(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                subject_channel_user_id=str(row.subject_channel_user_id),
                conversation_id=str(row.first_conversation_id),
                first_seen_at=row.first_seen_at,
                last_seen_at=row.last_seen_at,
                message_count=int(row.message_count),
                first_message_id=str(row.first_message_id),
                first_quote=str(row.first_quote or ""),
                intro_kind=IntroKind(row.intro_kind),
                conversation_name=str(row.display_name or row.title or ""),
                conversation_kind=str(row.kind),
                subject_display_name=names.get(str(row.subject_channel_user_id), ""),
            )
            for row in rows
        )


class SqlPersonEncounterForgetter:
    """遗忘某人时把他的接触记录一起清掉。

    **为什么必须做**：只删 ``fact_records`` / ``episode_records`` 的话，
    "最近认识谁"仍然会把这个人报出来——用户说"忘掉他"，她第二天还是记得
    他是谁、在哪认识的。这条和"向量也要一起清"是同一类错。

    身份坐标由组合根注入（identity → 渠道坐标），本类不认识 identity 模块。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        identity_lookup: Callable[[str, str], Awaitable[tuple[str, str, str] | None]],
    ) -> None:
        self._session_factory = session_factory
        self._identity_lookup = identity_lookup

    async def forget(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
    ) -> int:
        del predicates
        resolved = await self._identity_lookup(tenant_id, subject_identity_id)
        if resolved is None:
            return 0
        _channel_type, channel_instance_id, channel_user_id = resolved
        async with self._session_factory() as session, session.begin():
            result = await session.execute(
                delete(PersonEncounterRow).where(
                    PersonEncounterRow.tenant_id == tenant_id,
                    PersonEncounterRow.channel_instance_id == channel_instance_id,
                    PersonEncounterRow.subject_channel_user_id == channel_user_id,
                )
            )
            removed = result.rowcount  # type: ignore[attr-defined]
        return int(removed or 0)
