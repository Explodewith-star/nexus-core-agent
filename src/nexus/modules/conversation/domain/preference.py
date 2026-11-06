"""她的偏好：喜欢什么、讨厌什么。

**为什么这是一等公民而不是人设里的一句话。**

在此之前，她被问「喜欢吃什么」时**每次都现编**——人设里只有一句
「给一个自己的明确偏好」，没有内容。于是：

* 前后矛盾是必然结果（同一天既「我不吃东西」又「番茄锅我能吃」）；
* 「群里聊到她在乎的话题她会接」根本无法成立——她没有"在乎"的东西；
* 「有人踩她的雷她会怼」也无法成立——她**没有雷**。

**与「用户画像」的关系**：那是"他是谁"，这是"我是谁"。两者都曾被叫作
interest，混在一起。用户画像进证据池、用来理解对方；她的偏好**永远不进
证据池**，只用来决定她自己的态度。混起来的后果是门禁开始拿"她爱吃火锅"
去核验她说的话。

**为什么分两层存**：种子偏好是**设定**（文件，人可读可改可 review），
长出来的是**经历**（数据库表）。混在一起会让"她为什么喜欢这个"无法追溯。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError


class PreferenceKind(StrEnum):
    """喜欢 / 讨厌。

    **两者都会提升"她想不想开口"**：讨厌的东西也想怼一句。
    区别只在注入时的语气指引不同。
    """

    LIKE = "like"
    DISLIKE = "dislike"


class PreferenceState(StrEnum):
    """长出来的偏好的生命周期。

    ``CURIOUS`` 这一档是刻意的：直接把"别人提了一次"记成 ``LIKE``
    会让一次客套变成她的爱好。中间态既符合人（"好像还行？"），
    也给了撤回的空间。
    """

    CURIOUS = "curious"
    LIKE = "like"
    ARCHIVED = "archived"


@dataclass(frozen=True, kw_only=True)
class Preference(ValueObject):
    """一条偏好。

    ``topics`` **只能放具体名词/具体动作**。这是三轮实测的结论：
    抽象词（「哪家好吃」「探店」）会把语义重心撑宽，让不相关的话也拿高分
    （空档从 0.056 塌到 0.012，见 P 系列文档 §0.1）。``ABSTRACT_TOPIC_BANNED``
    由测试守着这条。
    """

    pref_id: str
    kind: PreferenceKind
    strength: float
    topics: tuple[str, ...] = ()
    """**喜欢**用：具体名词，交给 embedding 算相似度。"""

    patterns: tuple[str, ...] = ()
    """**不喜欢**用：字面短语，逐条做包含判断。

    为什么厌恶项不能用 embedding：真机实测（2026-11）发现它会把
    「你在干嘛呢」判成 0.696 的「被问是不是 AI」、「这道题好难啊」判成
    0.673 的「被当工具」——**第二人称的句子和"关于她的话"在向量空间里本来就挨得近**，
    这是模型的性质，不是阈值能修的。厌恶项误判的代价极高（她无缘无故翻脸），
    所以这里换成字面匹配：宁可在措辞变化时漏掉，也不要在正常聊天里误炸。
    """

    statement: str = ""
    behaviour: str = ""
    boundary: str = ""
    state: PreferenceState = PreferenceState.LIKE

    def __post_init__(self) -> None:
        if not 0.0 <= self.strength <= 1.0:
            raise InvalidValueError("strength 必须在 [0, 1]", value=self.strength)
        if not self.topics and not self.patterns:
            raise InvalidValueError("偏好必须有至少一个 topic 或 pattern", pref_id=self.pref_id)
        if not self.statement.strip():
            raise InvalidValueError("偏好必须有 statement", pref_id=self.pref_id)

    @property
    def is_literal(self) -> bool:
        """字面匹配的偏好（厌恶项）。

        **只有"喜欢"能让她主动插话**：不喜欢某样东西不会让你跳进一个群聊去
        抱怨，但被叫外号会当场反应。这条区分在参与决策里也是刹车。
        """
        return bool(self.patterns)


#: 禁止作为 **topic 本身** 的抽象词。
#:
#: **这不是洁癖，是实测出来的**：把这些词混进 topics 会让 embedding 的
#: 语义重心从"火锅/甜品"漂移到"泛生活话题"，于是"看了部片子""这个月业绩
#: 目标"都能拿到 0.58 分。真机上表现为「她什么话题都插嘴」。
#:
#: **判定用「整词相等」，不用子串包含**：`小吃` 含 `吃` 但它是具体名词，
#: 该留；而 topic 写成 `吃` 或 `哪家好吃` 才是问题。第一版用了子串匹配，
#: 把「小吃」误杀成抽象词——这种规则的误杀方向很危险，它会悄悄让她的
#: 兴趣面变窄。
ABSTRACT_TOPIC_BANNED: tuple[str, ...] = (
    "吃",
    "好吃",
    "美食",
    "吃的东西",
    "哪家好吃",
    "有什么好吃的",
    "探店",
    "推荐",
    "求推荐",
    "喜欢",
    "感兴趣",
    "聊聊",
    "生活",
    "享受",
    "一切",
    "各种",
)


@dataclass(frozen=True, kw_only=True)
class PreferenceHit(ValueObject):
    """这一轮命中了哪条偏好、多强。"""

    pref_id: str
    kind: PreferenceKind
    score: float
    strength: float

    @property
    def weight(self) -> float:
        """命中强度 × 这条偏好对她的重要程度。

        用乘而不是取分：一条 0.9 强度的偏好拿到 0.60 分，比一条 0.5 强度的
        拿到 0.62 分更该让她开口。
        """
        return self.score * self.strength


def match_literal(text: str | None, preferences: tuple[Preference, ...]) -> dict[str, float]:
    """字面匹配（厌恶项）：``{pref_id: 1.0}``。

    返回**常量 1.0** 而不是"匹配到几个"：命中一个模式就够她不舒服了，
    命中三个不会让她三倍不舒服。强度差异在 ``Preference.strength`` 里。
    """
    if not text:
        return {}
    haystack = text.lower().replace(" ", "")
    scores: dict[str, float] = {}
    for pref in preferences:
        if not pref.patterns:
            continue
        for pattern in pref.patterns:
            needle = pattern.lower().replace(" ", "")
            if needle and needle in haystack:
                scores[pref.pref_id] = 1.0
                break
    return scores


def pick_hit(scores: dict[str, float], preferences: tuple[Preference, ...]) -> PreferenceHit | None:
    """从逐条偏好得分里挑出最强的那个。``scores`` 为空或全 0 返回 ``None``。"""
    by_id = {pref.pref_id: pref for pref in preferences}
    best: PreferenceHit | None = None
    for pref_id, score in scores.items():
        pref = by_id.get(pref_id)
        if pref is None or score <= 0.0:
            continue
        candidate = PreferenceHit(
            pref_id=pref_id, kind=pref.kind, score=score, strength=pref.strength
        )
        if best is None or candidate.weight > best.weight:
            best = candidate
    return best


def decide_interest(
    hit: PreferenceHit | None, *, threshold: float, weight_threshold: float = 0.0
) -> bool:
    """这条消息值不值得让她开口。

    **双重门槛**：原始相似度要过 ``threshold``（挡住语义不相关的），
    加权后的 ``weight`` 也要过 ``weight_threshold``（挡住"擦边相关但
    她其实不太在乎"的）。

    设计目标是**精度优先**：漏接一次她少说一句话，没人会注意；误插一次
    全群都注意。
    """
    if hit is None:
        return False
    if hit.kind is not PreferenceKind.LIKE:
        # **厌恶项不驱动主动开口**：聊到你不喜欢的东西不会让你跳进一个群聊去
        # 抱怨，但被叫外号会当场反应。它能着色，不能当引擎。
        return False
    if hit.score < threshold:
        return False
    return hit.weight >= weight_threshold


def render_static(preferences: tuple[Preference, ...]) -> str:
    """渲染进**稳定前缀**的那一段（只有种子偏好，且确定性输出）。

    只放 ``statement``：``behaviour``/``boundary`` 是行为指引，放动态段
    更合适（它们和"这一轮命中了什么"一起看才有意义）。而这里必须是
    **逐字稳定**的——稳定前缀一变动，上下文缓存全灭。
    """
    likes = [pref for pref in preferences if pref.kind is PreferenceKind.LIKE]
    dislikes = [pref for pref in preferences if pref.kind is PreferenceKind.DISLIKE]
    lines: list[str] = []
    if likes:
        lines.append("你喜欢的东西：" + "；".join(pref.statement for pref in likes))
    if dislikes:
        lines.append("你不喜欢的：" + "；".join(pref.statement for pref in dislikes))
    if not lines:
        return ""
    lines.append(
        "这些是你自己的口味，说的时候是「我」的立场，不是转述别人。"
        "不要每句都提，也不要拿它当结论压人。"
    )
    return "\n".join(lines)


def render_hint(hit: PreferenceHit, preferences: tuple[Preference, ...]) -> str:
    """渲染进**动态段**的那一段：这一轮命中了什么、她会怎么反应。

    偏好命中必须落到"怎么表现"上，而不是只说"你关心这个"——
    这是第二阶段学到的：只给状态、不给动作，模型会自己选最省力的那种
    （通常是变短变硬）。
    """
    pref = next((item for item in preferences if item.pref_id == hit.pref_id), None)
    if pref is None:
        return ""
    lines: list[str] = []
    if pref.kind is PreferenceKind.LIKE:
        lines.append(f"这条消息说到了你在乎的东西（{pref.statement}）。")
        if pref.behaviour:
            lines.append(f"你可能会：{pref.behaviour}。")
    else:
        lines.append(f"这条消息踩到你不喜欢的点了（{pref.statement}）。")
        if pref.behaviour:
            lines.append(f"你大概会：{pref.behaviour}。")
    if pref.boundary:
        lines.append(f"但注意：{pref.boundary}。")
    return "\n".join(lines)


def candidate_in_source(candidate: str, source: str) -> bool:
    """候选话题是否真的出现在对方原话里（G1 的第三道保险）。

    **为什么必须校验**：``noticed`` 是模型在写回复的同一次调用里顺带产出的。
    它完全可能把**自己回复里**刚说过的词回填进去——那样就成了"她提到什么，
    她就喜欢什么"，正是回音室的入口，也正是 G1 要挡的东西。
    一句原话核对就能挡掉绝大多数这种回填，成本几乎为零。

    只做「归一化后包含」：要挡的是"凭空出现"，不是"说法略有出入"。
    """
    needle = normalize_topic(candidate)
    if not needle:
        return False
    return needle in normalize_topic(source)


def normalize_topic(raw: str) -> str:
    """把话题词归一化成稳定的 key（用于"同一样东西被不同人推荐"的去重）。

    只保留中文/字母数字，去掉标点与空白并转小写。这样「火锅」「火锅 ！」
    「火锅。」会落到同一个 key 上，而「火锅店」不会和「火锅」混。
    """
    return re.sub(r"[^\u4e00-\u9fff a-z0-9]", "", raw.strip().lower()).replace(" ", "")


@dataclass(frozen=True, kw_only=True)
class LearnedPreference(ValueObject):
    """一条从互动里长出来的偏好（对应 ``agent_preferences`` 一行）。"""

    pref_id: str
    topic: str
    state: PreferenceState
    strength: float
    endorsers: tuple[str, ...] = field(default=())
    source_message_ids: tuple[str, ...] = field(default=())

    def to_preference(self) -> Preference:
        return Preference(
            pref_id=self.pref_id,
            kind=PreferenceKind.LIKE,
            strength=self.strength,
            topics=(self.topic,),
            statement=f"最近觉得{self.topic}还挺有意思",
            state=self.state,
        )


def admit_candidate(*, endorsers: tuple[str, ...], seen_count: int) -> PreferenceState | None:
    """准入门槛（G1 + G2）。返回新的状态，``None`` 表示不采纳。

    ``seen_count`` 是"这条候选被观察到的次数"（不是人数）。

    **G1 拒绝自我繁殖**由调用方保证——它只能拿到**别人说的**内容。
    这一条是整套机制的命门：如果她自己在对话里提到「火锅」也算一次强化，
    几周后她只会聊火锅，而且越来越极端（推荐系统领域对自我强化反馈环的
    结论是一致的：暴露面收窄、偏好推向极端、最终显著偏离初始状态）。

    **G2 交叉验证**：同一个话题要 ≥2 个**不同的人**推荐过才转正。
    一个人重复三次不算——那可能只是他自己的爱好。
    """
    unique = {item for item in endorsers if item}
    if not unique:
        return None
    if len(unique) >= 2:
        return PreferenceState.LIKE
    if seen_count >= 1:
        return PreferenceState.CURIOUS
    return None


#: 发展出来的偏好上限。超过就按强度淘汰最弱的。
#:
#: 不设上限的后果不是"她懂得多"，而是"她什么都喜欢"——那等于没有偏好。
MAX_LEARNED_PREFERENCES = 12
#: 多少天没人提起就降权一半。
LEARNED_HALF_LIFE_DAYS = 180
#: 多少天没人提起就归档（不删，可追溯）。
LEARNED_ARCHIVE_DAYS = 360
