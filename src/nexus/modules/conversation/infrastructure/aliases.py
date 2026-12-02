"""``person_aliases`` 的 PostgreSQL 实现（G4）。

两件事：

1. **写入幂等**：自然主键 ``(tenant, instance, alias, channel_user_id)`` 冲突时
   只推进 ``valid_from``/``confidence``，不产生第二行——同一个介绍说两次不会变成两条；
2. **反查只认 ACTIVE**：``valid_to IS NULL``。别名纠正（"以后别叫孬蛋了"）走
   ``retire()`` 打墓碑，不物理删——历史消息里那个称呼还要能被解释。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, or_, select, text, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.domain.alias import AliasBinding, normalize_alias
from nexus.modules.conversation.infrastructure.models import InboundEventRow, PersonAliasRow


def _in_group(conversation_id: str) -> ColumnElement[bool]:
    return or_(
        select(InboundEventRow.message_id)
        .where(
            InboundEventRow.message_id == PersonAliasRow.source_message_id,
            InboundEventRow.tenant_id == PersonAliasRow.tenant_id,
            InboundEventRow.channel_instance_id == PersonAliasRow.channel_instance_id,
            InboundEventRow.conversation_id == conversation_id,
            InboundEventRow.payload["sender"]["display_name"].astext != "",
        )
        .exists(),
        PersonAliasRow.source_message_id.startswith(
            f"operator-alias:{conversation_id}:", autoescape=True
        ),
    )


class SqlPersonAliasRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def bind(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        aliases: Sequence[str],
        channel_user_id: str,
        source_message_id: str,
        at: datetime,
        confidence: float = 1.0,
    ) -> int:
        """把若干个称呼绑到同一个人身上。返回本次新增的条数。"""
        if not channel_user_id:
            return 0
        rows = [
            {
                "tenant_id": tenant_id,
                "channel_instance_id": channel_instance_id,
                "alias": normalize_alias(alias),
                "channel_user_id": channel_user_id,
                "confidence": max(0.0, min(1.0, confidence)),
                "source_message_id": source_message_id,
                "valid_from": at,
                "valid_to": None,
            }
            for alias in aliases
            if normalize_alias(alias)
        ]
        if not rows:
            return 0
        async with self._session_factory() as session, session.begin():
            existing = {
                row[0]
                for row in (
                    await session.execute(
                        select(PersonAliasRow.alias).where(
                            PersonAliasRow.tenant_id == tenant_id,
                            PersonAliasRow.channel_instance_id == channel_instance_id,
                            PersonAliasRow.channel_user_id == channel_user_id,
                            PersonAliasRow.alias.in_([row["alias"] for row in rows]),
                            PersonAliasRow.valid_to.is_(None),
                        )
                    )
                ).all()
            }
            stmt = pg_insert(PersonAliasRow).values(rows)
            await session.execute(
                stmt.on_conflict_do_update(
                    constraint="pk_person_aliases",
                    set_={
                        # 重新介绍同一称呼：把墓碑复活，并刷新时间。
                        "valid_to": None,
                        "valid_from": text(
                            "GREATEST(person_aliases.valid_from, EXCLUDED.valid_from)"
                        ),
                        "confidence": text(
                            "GREATEST(person_aliases.confidence, EXCLUDED.confidence)"
                        ),
                        "source_message_id": stmt.excluded.source_message_id,
                    },
                    where=(
                        ~PersonAliasRow.source_message_id.startswith("operator-alias:")
                        & or_(
                            PersonAliasRow.valid_to.is_(None),
                            stmt.excluded.valid_from > PersonAliasRow.valid_to,
                        )
                    ),
                )
            )
        return len([row for row in rows if row["alias"] not in existing])

    async def resolve(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        alias: str,
        conversation_id: str | None = None,
    ) -> tuple[str, ...]:
        """给一个称呼，返回它可能指向的渠道用户（ACTIVE）。

        返回元组而不是单值：**同一个称呼可能真的指两个人**（两个群都有"老王"）。
        由调用方按会话上下文取舍，这一层不猜。
        """
        needle = normalize_alias(alias)
        if not needle:
            return ()
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(PersonAliasRow.channel_user_id)
                    .where(
                        PersonAliasRow.tenant_id == tenant_id,
                        PersonAliasRow.channel_instance_id == channel_instance_id,
                        PersonAliasRow.alias == needle,
                        PersonAliasRow.valid_to.is_(None),
                    )
                    .where(_in_group(conversation_id) if conversation_id is not None else true())
                    .order_by(PersonAliasRow.valid_from.desc())
                )
            ).all()
        return tuple(dict.fromkeys(row[0] for row in rows))

    async def aliases_of(
        self, *, tenant_id: str, channel_instance_id: str, channel_user_id: str
    ) -> tuple[AliasBinding, ...]:
        """给一个人，列出他所有现用称呼。"""
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(PersonAliasRow.alias, PersonAliasRow.channel_user_id)
                    .where(
                        PersonAliasRow.tenant_id == tenant_id,
                        PersonAliasRow.channel_instance_id == channel_instance_id,
                        PersonAliasRow.channel_user_id == channel_user_id,
                        PersonAliasRow.valid_to.is_(None),
                    )
                    .order_by(PersonAliasRow.valid_from)
                )
            ).all()
        return tuple(AliasBinding(alias=row[0], channel_user_id=row[1]) for row in rows)

    async def retire(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        alias: str,
        at: datetime,
    ) -> int:
        """把某个称呼作废（"以后别叫孬蛋了"）。打墓碑，不物理删。"""
        needle = normalize_alias(alias)
        if not needle:
            return 0
        async with self._session_factory() as session, session.begin():
            result = await session.execute(
                update(PersonAliasRow)
                .where(
                    PersonAliasRow.tenant_id == tenant_id,
                    PersonAliasRow.channel_instance_id == channel_instance_id,
                    PersonAliasRow.alias == needle,
                    PersonAliasRow.valid_to.is_(None),
                )
                .values(valid_to=at + timedelta(seconds=1))
            )
        return int(getattr(result, "rowcount", 0) or 0)
