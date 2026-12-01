"""把已知事实渲染成 Prompt 的「相关记忆」段，以及会话模块看到的门面。

对外只暴露一个 ``ConversationMemory``：会话模块只需要"描述这个人"和"记下
这次对话"两件事，不该知道身份解析、账本、候选这些内部结构。

**为什么先做结构化事实、不做向量检索**：回答"我叫什么""我喜欢什么"只需要
按主语查当前有效事实，一个人通常十几条，一次全取回来既够用又便宜。
向量解决的是"我们三周前聊过的那个方案"这类语义召回，属于第二阶段。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog

from nexus.modules.knowledge.application.extract_memory import (
    ExtractionOutcome,
    MemoryExtractor,
    ObservationRequest,
)
from nexus.modules.knowledge.application.ports import FactRepository, IdentityResolver
from nexus.modules.knowledge.domain.facts import FactRecord, FactStatus
from nexus.modules.knowledge.domain.taxonomy import Predicate

LOGGER = structlog.get_logger(__name__)

#: 渲染顺序。人先看身份与标签，再看兴趣与生活，最后是计划——
#: 计划最容易过期，放最后能一眼看出是不是该更新了。
_RENDER_ORDER: tuple[Predicate, ...] = (
    Predicate.NICKNAME,
    Predicate.OCCUPATION,
    Predicate.CITY,
    Predicate.HOMETOWN,
    Predicate.AGE_GROUP,
    Predicate.MBTI,
    Predicate.ZODIAC,
    Predicate.INTEREST,
    Predicate.FANDOM,
    Predicate.FAVORITE_FOOD,
    Predicate.DISLIKE,
    Predicate.PET,
    Predicate.DAILY_ROUTINE,
    Predicate.PLAN,
    Predicate.FOOD_PREFERENCE,
    Predicate.PET_ATTITUDE,
    Predicate.LIFESTYLE_HABIT,
    Predicate.PERSON_TRAIT,
    Predicate.GAME_IDENTITY,
    Predicate.GAME_RANK,
    Predicate.GAME_SKILL,
    Predicate.GAME_PREFERENCE,
)

#: 中文标签。给模型看的是人话，不是 predicate 名——后者容易被误解。
#:
#: **新增谓词必须同步补标签**：``label_of`` 以前用 ``_LABELS[...]`` 取值，
#: F1 加了八个谓词却没补标签，于是**只要库里有一条新谓词事实**，
#: 渲染就 KeyError——表现是"有这个记忆就不回复"，而且难以联想到标签上去。
_LABELS: dict[Predicate, str] = {
    Predicate.NICKNAME: "称呼",
    Predicate.OCCUPATION: "职业/身份",
    Predicate.CITY: "所在城市",
    Predicate.HOMETOWN: "老家",
    Predicate.AGE_GROUP: "年龄段",
    Predicate.MBTI: "MBTI",
    Predicate.ZODIAC: "星座",
    Predicate.INTEREST: "爱好",
    Predicate.FANDOM: "追的圈子",
    Predicate.FAVORITE_FOOD: "爱吃的",
    Predicate.DISLIKE: "讨厌的",
    Predicate.PET: "宠物",
    Predicate.DAILY_ROUTINE: "作息",
    Predicate.PLAN: "近期计划",
    Predicate.FOOD_PREFERENCE: "口味",
    Predicate.PET_ATTITUDE: "对宠物的态度",
    Predicate.LIFESTYLE_HABIT: "生活习惯",
    Predicate.PERSON_TRAIT: "性子",
    Predicate.GAME_IDENTITY: "玩什么",
    Predicate.GAME_RANK: "段位",
    Predicate.GAME_SKILL: "会的招式",
    Predicate.GAME_PREFERENCE: "偏好",
}

_ORDER_INDEX: Mapping[str, int] = {p.value: i for i, p in enumerate(_RENDER_ORDER)}

#: **群里可以说的事实**（跨会话记忆的隐私边界，M11 后续）。
#:
#: 背景：关于这个人的事实本来就按人存、跨群与私聊共享（这是需求），
#: 于是她在私聊里知道的事**在群里也会被注入**。哪些能说、哪些不能说，
#: 判据只有一个：**这句话在一个有陌生人的群里说出来，会不会让当事人尴尬。**
#:
#: * 可以说：职业、兴趣、爱吃什么、讨厌什么、追的圈子、宠物、MBTI、星座、称呼
#:   —— 这些都是他会在饭桌上自己讲的
#: * 不能说：所在城市、老家、年龄段、作息、近期计划
#:   —— 单独看无害，但拼起来就是可识别的画像；而「他下个月要辞职」这类计划
#:   被第三方听到，是真会造成损失的
#:
#: **默认拒绝**：新加谓词如果忘了放进这张表，群里就不会注入它。
#: 宁可她在群里少记得一点，也不要替用户泄露。
GROUP_VISIBLE_PREDICATES: frozenset[Predicate] = frozenset(
    {
        Predicate.NICKNAME,
        Predicate.OCCUPATION,
        Predicate.MBTI,
        Predicate.ZODIAC,
        Predicate.INTEREST,
        Predicate.FANDOM,
        Predicate.FAVORITE_FOOD,
        Predicate.FOOD_PREFERENCE,
        Predicate.PET_ATTITUDE,
        Predicate.DISLIKE,
        Predicate.PET,
        # 玩什么游戏、什么段位，是饭桌上会自己讲的事；
        # 她在群里认不出理人的游戏反而更像机器。
        Predicate.GAME_IDENTITY,
        Predicate.GAME_RANK,
        Predicate.GAME_SKILL,
        Predicate.GAME_PREFERENCE,
    }
)


def is_group_visible(predicate: str) -> bool:
    """这个谓词能不能在有第三方的地方说。未知谓词一律视为不可说。"""
    try:
        return Predicate(predicate) in GROUP_VISIBLE_PREDICATES
    except ValueError:
        return False


#: 参与「兴趣分」的谓词（W4）。只放"他关心什么"这一类：
#: 城市/职业/作息是稳定属性，跟"这条消息值不值得接"无关。
_INTEREST_PREDICATES: frozenset[str] = frozenset(
    {
        Predicate.INTEREST.value,
        Predicate.FANDOM.value,
        Predicate.FOOD_PREFERENCE.value,
        Predicate.DISLIKE.value,
        Predicate.PET_ATTITUDE.value,
        Predicate.GAME_PREFERENCE.value,
        Predicate.GAME_SKILL.value,
    }
)

FactSourceConversations = Callable[[str, str, str, Sequence[str]], Awaitable[Mapping[str, str]]]
OwnedFactRetraction = Callable[[str, str, str, datetime], Awaitable[bool]]


@dataclass(frozen=True, slots=True, kw_only=True)
class FactAudience:
    conversation_id: str
    requester_channel_user_id: str
    direct: bool
    cross_session_enabled: bool = False

    def permits(
        self, subject_channel_user_id: str, source_conversation_id: str, predicate: str
    ) -> bool:
        owner = self.direct and self.requester_channel_user_id == subject_channel_user_id
        permitted_scope = source_conversation_id == self.conversation_id or (
            bool(source_conversation_id) and owner and self.cross_session_enabled
        )
        return permitted_scope and (owner or is_group_visible(predicate))


def label_of(predicate: str) -> str:
    """谓词的中文标签。用于画像渲染和遗忘确认语。

    确认语必须说人话："要忘掉『所在城市』吗" 比 "要忘掉 city 吗" 强得多——
    用户看不懂后者，也就无法判断自己确认的是什么。
    """
    if predicate == "commitment":
        return "承诺/欠账"
    if predicate == "episode":
        return "说过的经历/情节"
    try:
        return _LABELS[Predicate(predicate)]
    except (ValueError, KeyError):
        # 未知谓词宁可显示英文名，也不能让整段渲染炸掉。
        return predicate


def _drop_shadowed(records: Sequence[Any]) -> list[Any]:
    """同一（谓词 + scope）下，只留最长的那个说法。

    写入侧已经会退役被包含的旧值（G6），但**已有数据**里还可能并存：
    同一件事写成四条（胡辣汤配油饼 / 小油条 / 油条泡胡辣汤）。
    渲染时再挡一次，因为数据库里的行不会自己变得干净。

    只删"被别人包含"的那一条，且不跨谓词——"嗜好：猫"与"情绪：猫很好玩"是两件事。
    """
    kept: list[Any] = []
    for record in records:
        value = str(getattr(record, "value", "") or "").strip().lower()
        shadowed = False
        for other in records:
            if other is record:
                continue
            if getattr(other, "predicate", None) != getattr(record, "predicate", None) or getattr(
                other, "scope", ""
            ) != getattr(record, "scope", ""):
                continue
            other_value = str(getattr(other, "value", "") or "").strip().lower()
            if value and other_value != value and value in other_value:
                shadowed = True
                break
        if not shadowed:
            kept.append(record)
    return kept


def render_facts(facts: tuple[FactRecord, ...], *, group_visible_only: bool = False) -> str:
    """把当前有效事实渲染成一段文本。没有事实时返回空串。

    只渲染 ACTIVE：SUPERSEDED 是历史，混进来会让模型以为旧偏好仍然成立。

    ``group_visible_only``：在有第三方的地方（群聊）只灌能公开的那几类。
    跨会话记忆的隐私边界就在这一个参数上——事实本来就按人跨会话共享，
    所以"她在私聊里知道的"会自然流到群里；这张白名单是唯一闸门。

    **F3（2026-11-17）：带 scope 的事实按"对象"分组渲染。**
    之前每条各占一行（``game_rank: 王者`` / ``game_rank: 无痕``），
    模型得自己推断哪个属于哪个游戏——真机上她就把 A 游戏的段位安到了 B 游戏头上
    （「刘炼在你手里都得喊声哥」）。分组后每个对象一行，属性写在同一行里，
    就没有"它们是不是一回事"的推断空间了。
    """
    active = [
        fact
        for fact in facts
        if fact.status is FactStatus.ACTIVE and fact.source_message_id is not None
    ]
    if group_visible_only:
        active = [fact for fact in active if is_group_visible(fact.predicate)]
    if not active:
        return ""

    active = _drop_shadowed(active)
    ordered = sorted(active, key=lambda f: _ORDER_INDEX.get(f.predicate, len(_ORDER_INDEX)))
    lines = ["已知的关于对方的信息（来自他本人以前说过的话）："]

    # 先输出没有下级对象的单值属性（城市/职业这类），再按 scope 分组。
    plain = [fact for fact in ordered if not fact.scope]
    scoped: dict[str, list[FactRecord]] = {}
    for fact in ordered:
        if fact.scope:
            scoped.setdefault(fact.scope, []).append(fact)

    for fact in plain:
        lines.append(f"- {label_of(fact.predicate)}：{fact.value}")
    for scope, group in scoped.items():
        parts = "；".join(f"{label_of(fact.predicate)} {fact.value}" for fact in group)
        lines.append(f"- {scope}：{parts}")
    if scoped:
        # "没有就不写"——不写这句，她会把某个游戏的段位当成"这个人的段位"
        # 并自己补齐另一个游戏（真机上就编过"刘炼在你手里都得喊声哥"）。
        lines.append(
            "上面没写到的游戏/对象就是不知道：不要把一个游戏的段位、"
            "招式安到另一个游戏头上，也不要自己补一个名字。"
        )
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class FactView:
    """一条可以告诉模型的事实（G2 工具用）。

    比 ``describe()`` 多一层结构：工具要按 ``scope`` 分组渲染（"永劫无间：段位 X"），
    而字符串拼好的段落拿不回来。
    """

    predicate: str
    scope: str
    value: str
    label: str
    fact_id: str = ""
    recorded_at: datetime | None = None
    source_message_id: str = ""


class ConversationMemory:
    """会话模块看到的唯一记忆接口。

    两个核心方法对应两个时机：

    * ``describe`` 在**决定要不要回之前**调用，把对方画像拼进 Prompt；
    * ``observe`` 在**回复落库之后**调用，仅允许当前 source message 支持画像事实。

    来源防复活与版本快照接口单独暴露给发送安全门；普通画像读取仍可降级，
    但启用来源校验时快照查询失败会由调用方 fail-closed。
    """

    def __init__(
        self,
        *,
        identity: IdentityResolver,
        facts: FactRepository,
        extractor: MemoryExtractor | None = None,
        scoped_names: bool = False,
        fact_source_conversations: FactSourceConversations | None = None,
        owned_fact_retraction: OwnedFactRetraction | None = None,
    ) -> None:
        self._identity = identity
        self._facts = facts
        self._extractor = extractor
        self._scoped_names = scoped_names
        self._fact_source_conversations = fact_source_conversations
        self._owned_fact_retraction = owned_fact_retraction

    async def source_invalidated(self, *, tenant_id: str, source_message_id: str) -> bool:
        """Check the replay fence even when extraction itself is disabled."""
        return await self._facts.source_invalidated(
            tenant_id=tenant_id, source_message_id=source_message_id
        )

    async def source_message_ids(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        include_sensitive: bool,
    ) -> tuple[str, ...]:
        identity_id = await self._identity.resolve(
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
            channel_user_id=channel_user_id,
            seen_at=seen_at,
        )
        ledger = await self._facts.load_ledger(tenant_id=tenant_id, subject_identity_id=identity_id)
        return tuple(
            sorted(
                {
                    fact.source_message_id
                    for fact in ledger.facts
                    if fact.status is FactStatus.ACTIVE
                    and fact.source_message_id is not None
                    and (not self._scoped_names or fact.predicate != Predicate.NICKNAME)
                    and (include_sensitive or is_group_visible(fact.predicate))
                }
            )
        )

    async def invalidate_source(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        source_message_id: str,
        correction_message_id: str,
        at: datetime,
    ) -> int:
        identity_id = await self._identity.resolve(
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
            channel_user_id=channel_user_id,
            seen_at=at,
        )
        return await self._facts.invalidate_source(
            tenant_id=tenant_id,
            subject_identity_id=identity_id,
            source_message_id=source_message_id,
            correction_message_id=correction_message_id,
            reason_code="corrected",
            at=at,
        )

    async def record_fact(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        conversation_id: str,
        predicate: str,
        scope: str,
        value: str,
        at: datetime,
        source_message_id: str,
        evidence_text: str = "",
        raise_on_failure: bool = False,
    ) -> bool:
        """把一条已判定的事务事实写进画像（F4）。

        委托给抽取器完成：它才有事实账本、候选表与校验器，且那套写法已经过来源防复活与
        敏感度闸门。未启用抽取器（无模型/关闭）时返回 ``False``：
        宁可不记，也不写一条没人审过的事实。
        """
        if self._extractor is None:
            return False
        return await self._extractor.record_fact(
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
            channel_user_id=channel_user_id,
            conversation_id=conversation_id,
            predicate=predicate,
            scope=scope,
            value=value,
            at=at,
            source_message_id=source_message_id,
            evidence_text=evidence_text,
            raise_on_failure=raise_on_failure,
        )

    async def facts_for(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        include_sensitive: bool = True,
        display_name: str | None = None,
        audience: FactAudience | None = None,
    ) -> tuple[FactView, ...]:
        """按结构返回当前有效事实（G2）。

        只返回 ACTIVE 且有来源的；``include_sensitive=False`` 时按
        ``is_group_visible`` 白名单收窄——与 ``describe()`` 同一套口径，不另立标准。
        """
        try:
            identity_id = await self._identity.resolve(
                tenant_id=tenant_id,
                channel_type=channel_type,
                channel_instance_id=channel_instance_id,
                channel_user_id=channel_user_id,
                seen_at=seen_at,
                display_name=display_name,
            )
            ledger = await self._facts.load_ledger(
                tenant_id=tenant_id, subject_identity_id=identity_id
            )
        except Exception as exc:
            LOGGER.warning("memory.facts_for_failed", error=str(exc))
            return ()
        visible = [
            fact
            for fact in ledger.facts
            if fact.status is FactStatus.ACTIVE and fact.source_message_id is not None
        ]
        if audience is not None:
            if not audience.conversation_id or not audience.requester_channel_user_id:
                return ()
            owner = audience.direct and audience.requester_channel_user_id == channel_user_id
            include_sensitive = include_sensitive and owner
            source_lookup = self._fact_source_conversations
            if source_lookup is None or not visible:
                return ()
            try:
                scopes = await source_lookup(
                    tenant_id,
                    channel_type,
                    channel_instance_id,
                    tuple({fact.source_message_id for fact in visible if fact.source_message_id}),
                )
            except Exception as exc:
                LOGGER.warning("memory.fact_scope_failed", error_type=type(exc).__name__)
                return ()
            visible = [
                fact
                for fact in visible
                if fact.source_message_id is not None
                and fact.source_message_id in scopes
                and audience.permits(
                    channel_user_id, scopes[fact.source_message_id], fact.predicate
                )
            ]
        views: list[FactView] = []
        for fact in _drop_shadowed(visible):
            if fact.status is not FactStatus.ACTIVE or fact.source_message_id is None:
                continue
            if self._scoped_names and fact.predicate == Predicate.NICKNAME:
                continue
            if not include_sensitive and not is_group_visible(fact.predicate):
                continue
            views.append(
                FactView(
                    predicate=fact.predicate,
                    scope=fact.scope,
                    value=fact.value,
                    label=label_of(fact.predicate),
                    fact_id=fact.fact_id,
                    recorded_at=fact.valid_from,
                    source_message_id=fact.source_message_id,
                )
            )
        return tuple(views)

    async def manage_owned_fact(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        conversation_id: str,
        source_message_id: str,
        fact_id: str,
        at: datetime,
        value: str | None = None,
    ) -> bool:
        if self._owned_fact_retraction is None or (value is not None and self._extractor is None):
            return False
        identity_id = await self._identity.resolve(
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
            channel_user_id=channel_user_id,
            seen_at=at,
            display_name=None,
        )
        if value is None:
            return await self._owned_fact_retraction(tenant_id, identity_id, fact_id, at)
        if self._extractor is None:
            return False
        ledger = await self._facts.load_ledger(tenant_id=tenant_id, subject_identity_id=identity_id)
        target = next((fact for fact in ledger.facts if fact.fact_id == fact_id), None)
        if target is None:
            return False
        return await self._extractor.record_fact(
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
            channel_user_id=channel_user_id,
            conversation_id=conversation_id,
            predicate=target.predicate,
            scope=target.scope,
            value=value,
            at=at,
            source_message_id=source_message_id,
            replaces_fact_id=fact_id,
            evidence_text=value,
        )

    async def describe(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        display_name: str | None = None,
        include_sensitive: bool = True,
    ) -> str:
        """``include_sensitive=False`` 时不灌"不便公开"的那几类事实（群聊用）。

        注意这是**唯一**的跨会话隐私闸门：关于这个人的事实按 ``channel_user_id``
        存，所以在私聊里知道的事默认会出现在群里。见 ``GROUP_VISIBLE_PREDICATES``。
        """
        try:
            identity_id = await self._identity.resolve(
                tenant_id=tenant_id,
                channel_type=channel_type,
                channel_instance_id=channel_instance_id,
                channel_user_id=channel_user_id,
                seen_at=seen_at,
                display_name=display_name,
            )
            ledger = await self._facts.load_ledger(
                tenant_id=tenant_id, subject_identity_id=identity_id
            )
        except Exception as exc:
            LOGGER.warning("memory.describe_failed", error=str(exc))
            return ""
        return render_facts(
            tuple(
                fact
                for fact in ledger.facts
                if not self._scoped_names or fact.predicate != Predicate.NICKNAME
            ),
            group_visible_only=not include_sensitive,
        )

    async def evidence(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        display_name: str | None = None,
        include_sensitive: bool = True,
    ) -> tuple[tuple[str, str], ...]:
        """画像的「引用 + 文本」形态，供陈述核验做证据池。

        只取 ACTIVE：被取代的旧值不该再被引用来支撑一句回复。
        """
        try:
            identity_id = await self._identity.resolve(
                tenant_id=tenant_id,
                channel_type=channel_type,
                channel_instance_id=channel_instance_id,
                channel_user_id=channel_user_id,
                seen_at=seen_at,
                display_name=display_name,
            )
            ledger = await self._facts.load_ledger(
                tenant_id=tenant_id, subject_identity_id=identity_id
            )
        except Exception as exc:
            LOGGER.warning("memory.evidence_failed", error=str(exc))
            return ()
        return tuple(
            (f"fact:{fact.fact_id}", f"{label_of(fact.predicate)}：{fact.value}")
            for fact in ledger.facts
            if fact.status is FactStatus.ACTIVE
            and (not self._scoped_names or fact.predicate != Predicate.NICKNAME)
            and fact.source_message_id is not None
            and (include_sensitive or is_group_visible(fact.predicate))
        )

    async def interest_terms(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
    ) -> tuple[str, ...]:
        """这个人的兴趣词条（W4 用）。

        **只取「他关心什么」那一类谓词**，不取城市/职业/作息：那些是稳定属性，
        跟"这条消息值不值得接"无关。而 ``dislike`` 要算进去——有人在群里聊到
        他明确讨厌的东西，那正是他会接话的时刻。

        失败返回空元组（→ 兴趣分为 0 → 不主动说话）。宁可沉默，不要基于
        半份画像去插话。
        """
        try:
            identity_id = await self._identity.resolve(
                tenant_id=tenant_id,
                channel_type=channel_type,
                channel_instance_id=channel_instance_id,
                channel_user_id=channel_user_id,
                seen_at=seen_at,
            )
            ledger = await self._facts.load_ledger(
                tenant_id=tenant_id, subject_identity_id=identity_id
            )
        except Exception as exc:
            LOGGER.warning("memory.interest_terms_failed", error=str(exc))
            return ()
        return tuple(
            fact.value
            for fact in ledger.facts
            if fact.status is FactStatus.ACTIVE
            and fact.source_message_id is not None
            and fact.predicate in _INTEREST_PREDICATES
        )

    async def observe(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        conversation_id: str,
        source_message_id: str,
        text: str,
        history: str,
        occurred_at: datetime,
        workspace_id: str | None = None,
        display_name: str | None = None,
    ) -> ExtractionOutcome:
        if self._extractor is None or not text.strip():
            return ExtractionOutcome()
        try:
            return await self._extractor.observe(
                ObservationRequest(
                    tenant_id=tenant_id,
                    channel_type=channel_type,
                    channel_instance_id=channel_instance_id,
                    channel_user_id=channel_user_id,
                    conversation_id=conversation_id,
                    source_message_id=source_message_id,
                    text=text,
                    occurred_at=occurred_at,
                    workspace_id=workspace_id,
                    history=history,
                    display_name=display_name,
                )
            )
        except Exception as exc:  # pragma: no cover - 兜底，不该发生
            LOGGER.warning("memory.observe_failed", error=str(exc))
            return ExtractionOutcome(error="unexpected")


__all__ = ["ConversationMemory", "render_facts"]
