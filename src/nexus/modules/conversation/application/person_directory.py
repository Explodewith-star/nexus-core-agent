"""「这个人是谁」的唯一入口。

**为什么要有它**（2026-11-25）：同一个问题此前有五条互不相通的读路径——

* ``memory_tools._who_is``：称呼 → 人 → 事实
* ``social.people_named_in``：这句话里提到了谁
* ``EncounterTracker.recent``：最近打交道的人（熟人册）
* ``ConversationMemory.describe/evidence``：画像与事实
* ``SqlSocialRepository.context``：对某人的感情/态度

五条路径各自决定查哪张表，于是"改了 A 忘了 B"必然发生，而且症状极难定位：
2026-11-24 名册读的是 ``social_names``（5 行里 3 行是句子碎片）而不是
``person_aliases``（33 行干净），表现为"问少萝是谁她答不知道"；2026-11-25
证据池只查了发送者一个人的事实，于是"羊驼是谁"的正确答案被判无据、整条删光。

这里不新增表、不改契约：它只是把上面那些端口**组合**成一个一致的
``PersonContext``，让调用方问一次就拿到"名字 + 别名 + 在哪认识 + 事实"。
跨渠道合并同一个人（``persons`` 聚合）是另一件事，见进度文档 §6。

分层：本模块只依赖 Port（``PersonAliasStore`` / ``EncounterLookup`` /
``NamedPeopleQuery`` / ``ConversationMemory``），不碰 SQL，也不需要改容器
顺序——谁先建好谁都能用它。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from nexus.modules.conversation.application.ports import (
    ConversationMemory,
    NamedPeopleQuery,
    PersonAliasStore,
)
from nexus.modules.conversation.domain.encounter import Encounter, IntroKind

#: 熟人册/别名反查时看多久。``who_is`` 用一年：被问到的人可能很久没说话。
DEFAULT_LOOKBACK_DAYS = 365


@dataclass(frozen=True, kw_only=True)
class PersonContext:
    """一个"人"在本渠道里的全部已知信息。

    ``facts`` 是给模型看的画像文本，``fact_items`` 是给证据核验用的
    ``(ref, text)``——两者分开是因为用途不同：前者进 Prompt，后者只进证据池。
    """

    channel_user_id: str
    display_name: str = ""
    aliases: tuple[str, ...] = ()
    where: str = ""
    conversation_kind: str = ""
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    message_count: int = 0
    first_quote: str = ""
    intro_kind: IntroKind | None = None
    facts: str = ""
    fact_items: tuple[tuple[str, str], ...] = ()
    ambiguous: bool = False
    """这个称呼解析出不止一个人（调用方应当追问，而不是随便挑一个）。"""

    @property
    def name(self) -> str:
        """显示名字；没有就退回渠道 id（**不编一个名字**）。"""
        return self.display_name or self.channel_user_id

    @property
    def known(self) -> bool:
        """有没有任何可说的东西。全部为空时调用方应回答"不知道"。"""
        return bool(self.display_name or self.aliases or self.facts or self.message_count)


class EncounterLookup(Protocol):
    """接触时间线的最小读接口（``EncounterTracker`` 与仓储都满足）。"""

    async def recent(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        now: datetime,
        days: int = ...,
        limit: int = ...,
        exclude_user_ids: Sequence[str] = ...,
        conversation_id: str | None = None,
    ) -> Sequence[Encounter]: ...

    async def resolve(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        channel_user_ids: Sequence[str],
        conversation_id: str | None = None,
    ) -> Sequence[Encounter]: ...


class PersonDirectory(Protocol):
    """「这个人是谁」的唯一入口。所有读侧都必须走这里。"""

    async def by_alias(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        alias: str,
        at: datetime,
        include_sensitive: bool = True,
        conversation_id: str | None = None,
    ) -> PersonContext | None:
        """按称呼找人。查不到返回 ``None``（**不要伪造一个人**）。"""
        ...

    async def named_in(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        conversation_id: str,
        text: str,
        at: datetime,
        any_conversation: bool = False,
        include_sensitive: bool = True,
        limit: int = 2,
        with_facts: bool = True,
    ) -> tuple[PersonContext, ...]:
        """这句话里提到了哪些认识的人（最多 ``limit`` 个）。"""
        ...

    async def recent(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        at: datetime,
        days: int = 30,
        limit: int = 8,
        exclude_user_ids: Sequence[str] = (),
        include_sensitive: bool = True,
    ) -> tuple[PersonContext, ...]:
        """最近打过交道的人（按最后一次说话倒序、**按人去重**）。"""
        ...

    async def facts_of(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        at: datetime,
        include_sensitive: bool = True,
    ) -> PersonContext:
        """只取事实（画像 + 证据引用），不需要接触记录。"""
        ...


class LocalPersonDirectory:
    """用已有端口拼出来的 ``PersonDirectory``。

    刻意做成"组合"而不是新仓储：这些端口各自都已被测过，把它们串起来
    得到的是一致性，不是又一层的 SQL。``memory`` 为 ``None`` 时（未接入
    画像）事实字段保持为空，调用方行为与接入前一致。
    """

    def __init__(
        self,
        *,
        aliases: PersonAliasStore | None = None,
        encounters: EncounterLookup,
        named_people: NamedPeopleQuery | None = None,
        memory: ConversationMemory | None = None,
        lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    ) -> None:
        self._aliases = aliases
        self._encounters = encounters
        self._named_people = named_people
        self._memory = memory
        self._lookback_days = lookback_days

    # ------------------------------------------------------------------ 查询
    async def by_alias(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        alias: str,
        at: datetime,
        include_sensitive: bool = True,
        conversation_id: str | None = None,
    ) -> PersonContext | None:
        alias = alias.strip()
        if not alias or self._aliases is None:
            return None
        targets = await self._aliases.resolve(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            alias=alias,
            conversation_id=conversation_id,
        )
        if len(set(targets)) > 1:
            return PersonContext(channel_user_id="", ambiguous=True)
        records: dict[str, Encounter] = {}
        if targets:
            records = {
                item.subject_channel_user_id: item
                for item in await self._encounters.resolve(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    channel_user_ids=tuple(targets),
                    conversation_id=conversation_id,
                )
                if conversation_id is None or item.conversation_id == conversation_id
            }
        if not records:
            # 别名查不到时退一步按"显示名包含这个称呼"找——真人很少严格按别名说话。
            # 只在没命中别名时才扫，且窗口有界：这条兜底不该成为主要路径。
            recent = await self._encounters.recent(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                now=at,
                days=self._lookback_days,
                limit=50,
                conversation_id=conversation_id,
            )
            records = {
                item.subject_channel_user_id: item
                for item in recent
                if (conversation_id is None or item.conversation_id == conversation_id)
                and (alias in (item.subject_display_name or "") or alias in item.first_quote)
            }
        if not records:
            return None
        if len(records) > 1:
            return PersonContext(channel_user_id="", ambiguous=True)
        return await self._context(
            next(iter(records.values())),
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
            at=at,
            include_sensitive=include_sensitive,
            # ``who_is`` 自己会渲染结构化事实（predicate/value），这里只要"是谁"。
            # 多查一次画像既浪费，也让"只有 facts_for 的旧实现"直接报错。
            with_facts=False,
            conversation_id=conversation_id,
        )

    async def named_in(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        conversation_id: str,
        text: str,
        at: datetime,
        any_conversation: bool = False,
        include_sensitive: bool = True,
        limit: int = 2,
        with_facts: bool = True,
    ) -> tuple[PersonContext, ...]:
        if self._named_people is None or not text.strip():
            return ()
        named = await self._named_people.people_named_in(
            conversation_id=conversation_id,
            text=text,
            any_conversation=any_conversation,
        )
        user_ids: list[str] = []
        for _name, channel_user_id in named:
            if channel_user_id and channel_user_id not in user_ids:
                user_ids.append(channel_user_id)
        if not user_ids:
            return ()
        if not with_facts:
            names = {user_id: name for name, user_id in reversed(named)}
            return tuple(
                PersonContext(channel_user_id=user_id, display_name=names[user_id])
                for user_id in user_ids[:limit]
            )
        records = {
            item.subject_channel_user_id: item
            for item in await self._encounters.resolve(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_ids=tuple(user_ids[: max(limit, 2)]),
            )
        }
        contexts: list[PersonContext] = []
        for channel_user_id in user_ids[:limit]:
            record = records.get(channel_user_id)
            if record is None:
                # 有称呼但没有任何接触记录：**只给出身份，不编来源**。
                contexts.append(
                    await self._facts_only(
                        channel_user_id,
                        tenant_id=tenant_id,
                        channel_type=channel_type,
                        channel_instance_id=channel_instance_id,
                        at=at,
                        include_sensitive=include_sensitive,
                    )
                )
                continue
            contexts.append(
                await self._context(
                    record,
                    tenant_id=tenant_id,
                    channel_type=channel_type,
                    channel_instance_id=channel_instance_id,
                    at=at,
                    include_sensitive=include_sensitive,
                )
            )
        return tuple(contexts)

    async def recent(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        at: datetime,
        days: int = 30,
        limit: int = 8,
        exclude_user_ids: Sequence[str] = (),
        include_sensitive: bool = True,
    ) -> tuple[PersonContext, ...]:
        found = await self._encounters.recent(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            now=at,
            days=max(1, days),
            limit=max(1, limit),
            exclude_user_ids=exclude_user_ids,
        )
        return tuple(
            [
                await self._context(
                    item,
                    tenant_id=tenant_id,
                    channel_type=channel_type,
                    channel_instance_id=channel_instance_id,
                    at=at,
                    include_sensitive=include_sensitive,
                )
                for item in found
            ]
        )

    async def facts_of(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        at: datetime,
        include_sensitive: bool = True,
    ) -> PersonContext:
        return await self._facts_only(
            channel_user_id,
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
            at=at,
            include_sensitive=include_sensitive,
            with_evidence=True,
        )

    # ------------------------------------------------------------------ 内部
    async def _context(
        self,
        record: Encounter,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        at: datetime,
        include_sensitive: bool,
        with_facts: bool = True,
        conversation_id: str | None = None,
    ) -> PersonContext:
        user_id = record.subject_channel_user_id
        with_facts_result = (
            await self._facts_only(
                user_id,
                tenant_id=tenant_id,
                channel_type=channel_type,
                channel_instance_id=channel_instance_id,
                at=at,
                include_sensitive=include_sensitive,
            )
            if with_facts
            else PersonContext(channel_user_id=user_id)
        )
        bindings = (
            await self._aliases.aliases_of(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_id=user_id,
                conversation_id=conversation_id,
            )
            if self._aliases is not None
            else ()
        )
        aliases = tuple(binding.alias for binding in bindings if binding.alias)
        return PersonContext(
            channel_user_id=user_id,
            display_name=record.subject_display_name,
            aliases=aliases,
            where=record.conversation_name
            or ("私聊" if record.conversation_kind == "direct" else "某个群"),
            conversation_kind=record.conversation_kind,
            first_seen_at=record.first_seen_at,
            last_seen_at=record.last_seen_at,
            message_count=record.message_count,
            first_quote=record.first_quote,
            intro_kind=record.intro_kind,
            facts=with_facts_result.facts,
            fact_items=with_facts_result.fact_items,
        )

    async def _facts_only(
        self,
        channel_user_id: str,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        at: datetime,
        include_sensitive: bool,
        with_evidence: bool = False,
    ) -> PersonContext:
        """取画像；``with_evidence`` 才额外取事实引用。

        默认不取证据：`named_in` / `recent` 只是为了让模型"知道这个人是谁"，
        证据池由调用方按需再取一次——两个都取会让同一个人的事实被查两遍。
        """
        if self._memory is None:
            return PersonContext(channel_user_id=channel_user_id)
        describe = await self._memory.describe(
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
            channel_user_id=channel_user_id,
            seen_at=at,
            include_sensitive=include_sensitive,
        )
        if not with_evidence:
            return PersonContext(channel_user_id=channel_user_id, facts=describe)
        items = await self._memory.evidence(
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
            channel_user_id=channel_user_id,
            seen_at=at,
            include_sensitive=include_sensitive,
        )
        return PersonContext(
            channel_user_id=channel_user_id,
            facts=describe,
            fact_items=tuple((ref, text) for ref, text in items),
        )
