"""把已知事实渲染成 Prompt 的「相关记忆」段，以及会话模块看到的门面。

对外只暴露一个 ``ConversationMemory``：会话模块只需要"描述这个人"和"记下
这次对话"两件事，不该知道身份解析、账本、候选这些内部结构。

**为什么先做结构化事实、不做向量检索**：回答"我叫什么""我喜欢什么"只需要
按主语查当前有效事实，一个人通常十几条，一次全取回来既够用又便宜。
向量解决的是"我们三周前聊过的那个方案"这类语义召回，属于第二阶段。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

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
)

#: 中文标签。给模型看的是人话，不是 predicate 名——后者容易被误解。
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
        Predicate.DISLIKE,
        Predicate.PET,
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
        Predicate.FAVORITE_FOOD.value,
        Predicate.DISLIKE.value,
        Predicate.PET.value,
    }
)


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
    except ValueError:
        return predicate


def render_facts(facts: tuple[FactRecord, ...], *, group_visible_only: bool = False) -> str:
    """把当前有效事实渲染成一段文本。没有事实时返回空串。

    只渲染 ACTIVE：SUPERSEDED 是历史，混进来会让模型以为旧偏好仍然成立。

    ``group_visible_only``：在有第三方的地方（群聊）只灌能公开的那几类。
    跨会话记忆的隐私边界就在这一个参数上——事实本来就按人跨会话共享，
    所以"她在私聊里知道的"会自然流到群里；这张白名单是唯一闸门。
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
    ordered = sorted(active, key=lambda f: _ORDER_INDEX.get(f.predicate, len(_ORDER_INDEX)))
    lines = ["已知的关于对方的信息（来自他本人以前说过的话）："]
    for fact in ordered:
        lines.append(f"- {label_of(fact.predicate)}：{fact.value}")
    return "\n".join(lines)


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
    ) -> None:
        self._identity = identity
        self._facts = facts
        self._extractor = extractor
        self._scoped_names = scoped_names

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
