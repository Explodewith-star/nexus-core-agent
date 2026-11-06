"""偏好服务：合并种子与长出来的偏好、打分、渲染、观察。

**IO 全在这一层**，领域层（``domain/preference.py``）只负责"怎么算"。

三条贯穿全文件的约束：

1. **她的偏好永远不进证据池**。那是"用户说过的事实"的地盘；她的口味是她
   自己的，混进去会让门禁开始拿"她爱吃火锅"去核验她的话。
2. **种子进稳定前缀、命中信息进动态段**。种子是常量（保缓存），
   "这一轮命中了什么"每轮都变。
3. **G1 拒绝自我繁殖在这里实现**：只有 `sender != agent` 的内容才算
   "别人推荐"。这是防回音室的命门——她自己在对话里提到某样东西不算数。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import structlog

from nexus.modules.conversation.application.ports import ConversationUnitOfWork, PreferenceMatcher
from nexus.modules.conversation.domain.preference import (
    LEARNED_ARCHIVE_DAYS,
    LEARNED_HALF_LIFE_DAYS,
    MAX_LEARNED_PREFERENCES,
    LearnedPreference,
    Preference,
    PreferenceHit,
    PreferenceKind,
    PreferenceState,
    admit_candidate,
    candidate_in_source,
    decide_interest,
    match_literal,
    normalize_topic,
    pick_hit,
    render_hint,
    render_static,
)
from nexus.shared.application.clock import Clock
from nexus.shared.domain.base import ValueObject

LOGGER = structlog.get_logger(__name__)

#: 候选话题的观察窗口（G2 交叉验证要在"近期"里数不同的人）。
CANDIDATE_WINDOW = timedelta(days=60)
#: 一个话题至少几个字才值得当候选（单字太泛，"吃"会进来）。
MIN_CANDIDATE_CHARS = 2
#: 候选话题的最大长度（模型偶尔会吐一整句）。
MAX_CANDIDATE_CHARS = 12
#: 只有这两种感觉下"别人推荐的"才可能长成她的爱好。
#: 中性/负面时她只是没被冒犯，并不是被打动——把那种时刻也记成爱好，
#: 三周后她就会喜欢上所有跟人聊过的东西。
LEARNABLE_FEELINGS = frozenset({"pleased", "warmed"})


@dataclass(frozen=True, kw_only=True)
class PreferenceConfig(ValueObject):
    """偏好相关开关。

    ``interest_threshold`` 是**原始相似度**门槛（0.64 = bge-m3 实测空档中点）。
    ``weight_threshold`` 是"命中强度 × 偏好强度"的门槛，挡住"擦边相关但
    她其实不太在乎"的。
    """

    enabled: bool = True
    interest_threshold: float = 0.64
    weight_threshold: float = 0.30
    learn_enabled: bool = True
    #: Learned preferences currently lack message-level provenance.
    allow_untracked_learned: bool = True


@dataclass(frozen=True, kw_only=True)
class PreferenceSnapshot(ValueObject):
    """某一刻"她的口味"。

    **种子与长出来的必须分开存**，因为它们的去处不同：

    * 种子 → **稳定前缀**。它是常量，逐字稳定，不影响上下文缓存。
    * 长出来的 → **只进动态段与打分**。它随互动变化，放进稳定前缀会让
      前缀每轮都变，**上下文缓存全灭**（命中价是未命中的 1/50）。
    """

    seeds: tuple[Preference, ...] = ()
    learned: tuple[Preference, ...] = ()
    hit: PreferenceHit | None = None
    source_message_ids: tuple[str, ...] = ()

    @property
    def preferences(self) -> tuple[Preference, ...]:
        """两者合并，用于打分与命中渲染。"""
        return (*self.seeds, *self.learned)

    def render_static(self) -> str:
        """稳定前缀里那一段——**只有种子**，逐字稳定。"""
        return render_static(self.seeds)

    def render_hint(self) -> str:
        """动态段里那一段（这一轮命中了什么、她会怎么反应）。"""
        if self.hit is None:
            return ""
        return render_hint(self.hit, self.preferences)

    def groups(self) -> dict[str, tuple[str, ...]]:
        """给 embedding 打分器用：``{pref_id: topics}``。

        **只放有 topics 的**：厌恶项走字面匹配，把它们塞进来会让
        「你在干嘛呢」拿到 0.69 的「被问是不是 AI」——实测过的误炸。
        """
        return {item.pref_id: item.topics for item in self.preferences if item.topics}

    def literal_scores(self, text: str | None) -> dict[str, float]:
        """字面匹配的得分（厌恶项）。"""
        return match_literal(text, self.preferences)


def merge(
    seeds: Sequence[Preference], learned: Sequence[LearnedPreference]
) -> tuple[Preference, ...]:
    """种子 + 长出来的，合并成一份。

    **种子优先**：同一个 pref_id 在两边都有时，以种子为准——种子是设定，
    人在文件里改过的东西不该被数据覆盖。长出来的若与种子重名，说明它已经
    是既定口味，直接丢掉即可。
    """
    seed_ids = {item.pref_id for item in seeds}
    # 按**话题**去重而不是按 id：种子的 id 是人起的（``hotpot``），
    # 长出来的是话题本身（``火锅``），只比 id 必然漏。漏了的后果是同一件事
    # 在她的自我描述里出现两遍（"我爱吃火锅" + "最近觉得火锅还挺有意思"），
    # 模型会当成两个不同的偏好分别强调。
    seed_topics = {normalize_topic(topic) for item in seeds for topic in item.topics}
    collected = list(seeds)
    for item in learned[:MAX_LEARNED_PREFERENCES]:
        if item.pref_id in seed_ids:
            continue
        if item.state is PreferenceState.ARCHIVED:
            continue
        if normalize_topic(item.topic) in seed_topics:
            continue
        collected.append(item.to_preference())
    return tuple(collected)


class PreferenceService:
    """打分 + 渲染 + 观察。**不做缓存**——一轮一次库读，比缓存放脏值便宜。"""

    def __init__(
        self,
        uow_factory: Callable[[], ConversationUnitOfWork],
        seeds: Sequence[Preference],
        matcher: PreferenceMatcher | None,
        clock: Clock,
        config: PreferenceConfig | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._seeds = tuple(seeds)
        self._matcher = matcher
        self._clock = clock
        self._config = config or PreferenceConfig()

    @property
    def config(self) -> PreferenceConfig:
        return self._config

    async def load(
        self,
        *,
        agent_id: str,
        text: str | None,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> PreferenceSnapshot:
        """加载并匹配一条消息。"""
        return await self.load_batch(
            agent_id=agent_id,
            texts=(text,),
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
        )

    async def load_batch(
        self,
        *,
        agent_id: str,
        texts: Sequence[str | None],
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> PreferenceSnapshot:
        """一次加载偏好，并逐条匹配一批消息后取最强命中。

        任何一步失败都退回"她什么都不在乎"，**不抛异常**：偏好是增强项，
        坏了最多是"她变得没主见"，不该拖垮回复。
        """
        if not self._config.enabled:
            return PreferenceSnapshot(seeds=self._seeds)

        learned: tuple[LearnedPreference, ...] = ()
        try:
            async with self._uow_factory() as uow:
                learned = tuple(
                    await uow.preferences.active(
                        agent_id,
                        require_sources=not self._config.allow_untracked_learned,
                        tenant_id=tenant_id,
                        channel_type=channel_type,
                        channel_instance_id=channel_instance_id,
                    )
                )
        except Exception as exc:  # pragma: no cover - 仓储约定不抛，兜底
            LOGGER.warning("preference.load_failed", error=str(exc))

        learned_only = tuple(
            item
            for item in merge(self._seeds, learned)
            if item.pref_id not in {seed.pref_id for seed in self._seeds}
        )
        preferences = (*self._seeds, *learned_only)
        snapshot = PreferenceSnapshot(seeds=self._seeds, learned=learned_only)
        scores: dict[str, float] = {}
        for text in texts:
            for pref_id, score in snapshot.literal_scores(text).items():
                scores[pref_id] = max(scores.get(pref_id, 0.0), score)

        groups = snapshot.groups()
        if self._matcher is not None and groups and any(text and text.strip() for text in texts):
            try:
                matched = await self._matcher.score_groups_batch(texts=texts, groups=groups)
                if len(matched) != len(texts):
                    raise ValueError("偏好批量打分结果数与输入消息数不一致")
                for message_scores in matched:
                    for pref_id, score in message_scores.items():
                        scores[pref_id] = max(scores.get(pref_id, 0.0), score)
            except Exception as exc:  # pragma: no cover
                LOGGER.warning("preference.score_failed", error=str(exc))
        hit = pick_hit(scores, preferences) if scores else None
        learned_ids = {item.pref_id for item in learned_only}
        source_message_ids = tuple(
            sorted(
                {
                    message_id
                    for item in learned
                    if item.pref_id in learned_ids
                    for message_id in item.source_message_ids
                }
            )
        )
        return PreferenceSnapshot(
            seeds=self._seeds,
            learned=learned_only,
            hit=hit,
            source_message_ids=source_message_ids,
        )

    def should_chime_in(self, hit: PreferenceHit | None) -> bool:
        """这条消息值不值得让她开口（A3/A4）。"""
        return decide_interest(
            hit,
            threshold=self._config.interest_threshold,
            weight_threshold=self._config.weight_threshold,
        )

    async def observe(
        self,
        *,
        agent_id: str,
        candidate: str | None,
        endorser: str,
        now: datetime,
        source_message_id: str | None = None,
        source_messages: Sequence[tuple[str, str]] = (),
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
        source_text: str | None = None,
        feeling: str = "",
    ) -> None:
        """记一次"别人推荐了某样东西"。

        四道前置检查，任何一道不过就直接返回（静默，不抛）：偏好是增强项，
        学错了的代价远大于没学到。

        1. **G1 拒绝自我繁殖**：``endorser`` 必须**不是她自己**。调用方传
           ``sender_channel_user_id``，这里再挡一次——这是命门，不能只靠
           调用方自觉。
        2. **她当时得是开心的**（``feeling`` 是 ``pleased``/``warmed``）。
           "别人推荐的"和"她被打动的"是两件事，只有后者才会长成爱好。
        3. **候选必须真的出现在对方原话里**。模型完全可能把回复里的词
           回填成 noticed，不校验就会把她自己说的话记成她的新爱好
           （回音室正是这么长出来的）。
        4. 长度与形态（具体名词、2~12 字），见下面的门槛。
        """
        if not self._config.learn_enabled or agent_id == endorser:
            return
        if feeling not in LEARNABLE_FEELINGS:
            return
        topic = (candidate or "").strip()
        if source_text is not None and topic and not candidate_in_source(topic, source_text):
            LOGGER.info("preference.candidate_not_grounded", topic=topic)
            return
        source_ids = tuple(
            sorted(
                {
                    message_id
                    for message_id, text in source_messages
                    if candidate_in_source(topic, text)
                }
            )
        )
        if not source_messages and source_message_id is not None:
            source_ids = (source_message_id,)
        if not self._config.allow_untracked_learned and not source_ids:
            return
        if not (MIN_CANDIDATE_CHARS <= len(topic) <= MAX_CANDIDATE_CHARS):
            return
        topic_key = normalize_topic(topic)
        if len(topic_key) < MIN_CANDIDATE_CHARS:
            return

        try:
            async with self._uow_factory() as uow:
                await self._observe_in(
                    uow,
                    agent_id,
                    topic_key,
                    topic,
                    endorser,
                    now,
                    source_message_ids=source_ids,
                    tenant_id=tenant_id,
                    channel_type=channel_type,
                    channel_instance_id=channel_instance_id,
                )
        except Exception as exc:  # pragma: no cover - 学习是增强项
            LOGGER.warning("preference.observe_failed", error=str(exc))

    async def _observe_in(
        self,
        uow: ConversationUnitOfWork,
        agent_id: str,
        topic_key: str,
        topic: str,
        endorser: str,
        now: datetime,
        *,
        source_message_ids: Sequence[str],
        tenant_id: str | None,
        channel_type: str | None,
        channel_instance_id: str | None,
    ) -> None:
        sources: Sequence[str | None] = source_message_ids or (None,)
        for source_message_id in sources:
            await uow.preferences.record_candidate(
                agent_id=agent_id,
                topic_key=topic_key,
                topic=topic,
                endorser=endorser,
                occurred_at=now,
                source_message_id=source_message_id,
                tenant_id=tenant_id,
                channel_type=channel_type,
                channel_instance_id=channel_instance_id,
            )
        pending = await uow.preferences.candidates(
            agent_id,
            since=now - CANDIDATE_WINDOW,
            require_sources=not self._config.allow_untracked_learned,
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
        )
        current = next((item for item in pending if item[0] == topic_key), None)
        if current is None:
            return
        _, endorsers, seen_count = current
        new_state = admit_candidate(endorsers=endorsers, seen_count=seen_count)
        if new_state is None:
            return
        # 强度随「有多少不同的人推荐过」上升，但不超过 0.8——
        # 永远低于种子偏好（0.9）。**长出来的东西不该盖过设定**。
        strength = min(0.8, 0.3 + 0.25 * (len(set(endorsers)) - 1))
        await uow.preferences.promote(
            agent_id=agent_id,
            topic_key=topic_key,
            state=new_state.value,
            strength=strength,
        )
        await uow.commit()
        LOGGER.info(
            "preference.learned",
            topic=topic,
            state=new_state.value,
            endorsers=list(endorsers),
        )

    async def maintain(self, *, agent_id: str, now: datetime) -> int:
        """定期维护：按「多久没人提起」降权/归档。返回归档条数。"""
        try:
            async with self._uow_factory() as uow:
                archived = await uow.preferences.decay(
                    agent_id=agent_id,
                    now=now,
                    half_life_days=LEARNED_HALF_LIFE_DAYS,
                    archive_days=LEARNED_ARCHIVE_DAYS,
                )
                await uow.commit()
                return archived
        except Exception as exc:  # pragma: no cover
            LOGGER.warning("preference.decay_failed", error=str(exc))
            return 0


def classify(hit: PreferenceHit | None) -> PreferenceKind | None:
    """命中的是喜欢还是讨厌。给语气着色用。"""
    return None if hit is None else hit.kind
