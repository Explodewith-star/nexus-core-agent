"""心智状态：心情与关系的纯函数演化。

**为什么这一层最重要的不是"有情绪"，而是"情绪会自己走"。**
不衰减的状态等于单向积累：被冒犯一次就永远记仇、被夸一次就永远开心。
那比没有状态更假——用户第二次挑衅时得到的反应和第一次一样，一眼就穿。

**为什么全在这里（领域层）**：状态演化必须是可重放的纯函数
（``state + events + now -> state``）。理由和项目其它部分一致——
灰度对比、故障回放、"她当时为什么那样回"的事后复盘，全靠这一点。
所以这里不读时钟、不查库、只依赖入参。

**为什么心情由模型自评而不是关键词**：用"滚/臭/累"这类词表猜情绪，
误判率远高于收益（"滚"出现在"滚动重启"里）。而模型每轮本来就要理解上下文，
让它顺带说一句"这轮让我什么感觉"是零成本且更准的。代码负责的是**边界**：
单轮增量有上限、整体有界、随时间回归基线。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.domain.time import local_time

# ------------------------------------------------------------------ 时段

DAY_START_HOUR = 6
NOON_HOUR = 12
EVENING_HOUR = 18
LATE_NIGHT_HOUR = 23


class TimeBand(StrEnum):
    """一天里的四个时段。深夜和白天说出来的话不该一样。"""

    LATE_NIGHT = "late_night"
    MORNING = "morning"
    AFTERNOON = "afternoon"
    EVENING = "evening"


def time_band(now: datetime, *, utc_offset_hours: float = 8.0) -> TimeBand:
    """按本地小时判断时段。

    输入可以是任意带时区的同一时刻，只转换一次到配置偏移。
    使用固定偏移而非读取 tzdata，保持领域层纯函数。
    """
    local_hour = local_time(now, utc_offset_hours=utc_offset_hours).hour
    if local_hour >= LATE_NIGHT_HOUR or local_hour < DAY_START_HOUR:
        return TimeBand.LATE_NIGHT
    if local_hour < NOON_HOUR:
        return TimeBand.MORNING
    if local_hour < EVENING_HOUR:
        return TimeBand.AFTERNOON
    return TimeBand.EVENING


#: 深夜的基线耐心低一档：真人半夜被吵起来脾气都不好。
LATE_NIGHT_PATIENCE_PENALTY = 0.15


# ------------------------------------------------------------------ 评价


class Appraisal(StrEnum):
    """这一轮互动让她是什么感觉。**由模型自评**（见模块文档）。

    只允许这几种：开放词表会让状态漂移不可控，也没法测。
    """

    NEUTRAL = "neutral"
    PLEASED = "pleased"  # 开心、被逗笑
    WARMED = "warmed"  # 被暖到、被关心
    ANNOYED = "annoyed"  # 被反复起哄、被质问
    HURT = "hurt"  # 被冒犯、被贬低
    TIRED = "tired"  # 聊累了、话题沉重


#: 每种评价对应的**目标心情**（EMA 的吸引点，**同时就是这一档的上限**）。
#:
#: ``(valence, arousal, patience 相对基线的偏移)``。
#:
#: **这张表就是"她能有多难受"的天花板**，这是第二阶段最核心的一次修正。
#: 第一版把评价当成**增量**线性累加（每次 annoyed 就 -0.12），于是两三个回合
#: 就把三维全部顶到硬边界——真机实测 `agent_moods = (-1.0, 1.0, 0.0)`，
#: 每一轮注入给模型的都是「已经很不耐烦了」，用户看到的是一台顶嘴机器。
#:
#: 改成目标点之后，**单轮再猛也到不了 target 之外**：`annoyed` 无论重复多少次
#: 都只能把她推到 -0.45（读作"心里不太舒服"），要更糟必须真的出现 `hurt`
#: 级别的冒犯。`-1.0` 从结构上不可达——饱和问题被消掉，而不是靠 clamp 硬按。
#: 依据：ALMA 分层情感模型（Gebhard）的 mood 饱和与 habituation 机制。
APPRAISAL_TARGETS: dict[Appraisal, tuple[float, float, float]] = {
    Appraisal.NEUTRAL: (0.00, 0.35, 0.00),
    Appraisal.PLEASED: (0.55, 0.60, 0.10),
    Appraisal.WARMED: (0.65, 0.40, 0.15),
    Appraisal.ANNOYED: (-0.45, 0.55, -0.35),
    Appraisal.HURT: (-0.70, 0.60, -0.55),
    Appraisal.TIRED: (-0.25, 0.12, -0.20),
}

#: 每轮向目标点靠拢的基础比例。
#:
#: 0.45 意味着**一条消息不能让她变色**：第一轮只走到目标的 45%（-0.20），
#: 第二轮到 -0.31，第三轮 -0.36，之后渐近 -0.45。这个节奏和真人一致——
#: 被说一句就翻脸的人不是脾气差，是不正常。
ABSORB_ALPHA = 0.45

#: 同类评价连续出现时的钝化系数（习惯化 / habituation）。
#:
#: 索引是**连续次数**（0 表示第一次）。同一个 appraisal 第 2 次起效果递减，
#: 第 4 次只剩 0.4——这是"懒得跟你计较"的数学形式，也是唯一能阻止
#: "越骂越冷"的机制。换了 appraisal（比如从 annoyed 变成 hurt）或隔一段
#: 时间没互动，就回到 1.0。
HABITUATION_FACTORS: tuple[float, ...] = (1.0, 0.75, 0.55, 0.40)
#: 习惯化失效时间：超过这么久没有同类互动，钝化清零。
HABITUATION_RESET = timedelta(minutes=30)


@dataclass(frozen=True, kw_only=True)
class Mood(ValueObject):
    """当下的心情。三个维度都是 0 附近的归一化量。

    ``valence`` 好坏、``arousal`` 激活程度、``patience`` 耐心。
    只取三个而不是 PAD/OCС 那种完整模型：**能被注入 prompt 且模型能用得上的**
    只有这两三句话，维度再多也只是自我安慰。
    """

    valence: float = 0.0
    arousal: float = 0.35
    patience: float = 0.7

    def __post_init__(self) -> None:
        if not -1.0 <= self.valence <= 1.0:
            raise InvalidValueError("valence 必须在 [-1, 1]", value=self.valence)
        if not 0.0 <= self.arousal <= 1.0:
            raise InvalidValueError("arousal 必须在 [0, 1]", value=self.arousal)
        if not 0.0 <= self.patience <= 1.0:
            raise InvalidValueError("patience 必须在 [0, 1]", value=self.patience)

    @classmethod
    def baseline(cls, band: TimeBand) -> Mood:
        """基线：心情平静、耐心按时段。衰减就是往这里回。"""
        patience = 0.7 - (LATE_NIGHT_PATIENCE_PENALTY if band is TimeBand.LATE_NIGHT else 0.0)
        return cls(valence=0.0, arousal=0.35, patience=patience)

    def explain(self) -> str:
        """一句话描述当下心情，给 prompt 用。

        刻意不报数字：模型对"valence=0.2"没有体感，对"心情不错"有体感。

        **档位要够细**。第一版只有「有点烦 / 心情不错 / 还行」三档，结果连续
        两轮被挑衅之后注入的文本一个字都没变，模型完全看不出态度在恶化——
        状态有了，但它表达不出来，等于没有。现在每个维度至少四档，
        保证"明显更糟"能落进不同的措辞里。
        """
        parts = [_valence_word(self.valence)]
        if self.arousal >= 0.75:
            parts.append("有点上头")
        elif self.arousal <= 0.15:
            parts.append("有点累")
        parts.append(_patience_word(self.patience))
        return "，".join(parts)


#: 各维度的回归半衰期。
#:
#: **第二阶段全部收紧**：心情是"今天有点丧"，不该跨半天；耐心是短期资源。
#: 第一版 valence 6h / patience 90min，配合线性累加导致的状态几乎不会回落——
#: 用户隔了一个小时再来，接到的还是同一个被打穿的她。
#:
#: **耐心最短**还有第二个理由：心情是全局的（一个 Agent 只有一份），而挑衅是
#: **某个人**给的。耐心若挂得久，一个人在群里连怼两句，接下来一小时她对所有人
#: 都没耐心——那是迁怒。45 分钟让这种污染天然有界。
VALENCE_HALF_LIFE = timedelta(hours=2)
AROUSAL_HALF_LIFE = timedelta(minutes=90)
PATIENCE_HALF_LIFE = timedelta(minutes=45)


def decay(value: float, *, baseline: float, elapsed: timedelta, half_life: timedelta) -> float:
    """指数回归基线。

    用半衰期而不是线性回落：线性会让"刚吵完"和"吵完三小时"的差别变得一模一样，
    而指数才符合"气慢慢消"的体感。
    """
    if elapsed <= timedelta(0) or half_life <= timedelta(0):
        return value
    factor: float = 0.5 ** (elapsed.total_seconds() / half_life.total_seconds())
    return baseline + (value - baseline) * factor


def settle(mood: Mood, *, elapsed: timedelta, band: TimeBand) -> Mood:
    """让心情朝基线走一段。**每轮生成前都要先走这一步。**

    否则"她三小时没说话"和"她刚说完上一句"会从同一个状态继续。
    """
    base = Mood.baseline(band)
    return Mood(
        valence=decay(
            mood.valence, baseline=base.valence, elapsed=elapsed, half_life=VALENCE_HALF_LIFE
        ),
        arousal=decay(
            mood.arousal, baseline=base.arousal, elapsed=elapsed, half_life=AROUSAL_HALF_LIFE
        ),
        patience=decay(
            mood.patience, baseline=base.patience, elapsed=elapsed, half_life=PATIENCE_HALF_LIFE
        ),
    )


def target_mood(appraisal: Appraisal, band: TimeBand) -> Mood:
    """这一档评价的**目标心情**。EMA 朝它走，因此它同时是上限。"""
    base = Mood.baseline(band)
    valence, arousal, patience_delta = APPRAISAL_TARGETS[appraisal]
    return Mood(
        valence=_clamp(valence, -1.0, 1.0),
        arousal=_clamp(arousal, 0.0, 1.0),
        patience=_clamp(base.patience + patience_delta, 0.0, 1.0),
    )


@dataclass(frozen=True, kw_only=True)
class Habituation(ValueObject):
    """同类评价连续出现了几次。用来钝化反应（ALMA 的 habituation）。

    **为什么必须持久化**：不存的话每次从 0 开始，"第 4 次起反应明显变淡"
    这件事永远不会发生，她就会一直以同等强度被同一件事激怒。
    """

    appraisal: Appraisal | None = None
    streak: int = 0
    at: datetime | None = None

    def after(self, appraisal: Appraisal, *, now: datetime) -> Habituation:
        if (
            self.appraisal is appraisal
            and self.at is not None
            and now - self.at <= HABITUATION_RESET
        ):
            return Habituation(appraisal=appraisal, streak=self.streak + 1, at=now)
        return Habituation(appraisal=appraisal, streak=1, at=now)

    @property
    def factor(self) -> float:
        """0.4~1.0。``streak`` 是"含本次共几次"，所以索引取 ``streak-1``。"""
        index = max(0, self.streak - 1)
        if index >= len(HABITUATION_FACTORS):
            return HABITUATION_FACTORS[-1]
        return HABITUATION_FACTORS[index]


def absorb(
    mood: Mood,
    appraisal: Appraisal,
    *,
    band: TimeBand,
    habituation: Habituation | None = None,
) -> Mood:
    """把这一轮的评价**吸收**进心情：朝目标点走一段，而不是加上一个增量。

    这是 M7 的核心改动。增量式（``mood + delta``）在数学上无界——
    同一个刺激重复 N 次就必然打穿；指数移动平均有界，因为它只会**趋近**
    目标点，不会越过。习惯化再让重复刺激的推进幅度递减。
    """
    goal = target_mood(appraisal, band)
    factor = 1.0 if habituation is None else habituation.factor
    alpha = ABSORB_ALPHA * factor
    return Mood(
        valence=_clamp(mood.valence + alpha * (goal.valence - mood.valence), -1.0, 1.0),
        arousal=_clamp(mood.arousal + alpha * (goal.arousal - mood.arousal), 0.0, 1.0),
        patience=_clamp(mood.patience + alpha * (goal.patience - mood.patience), 0.0, 1.0),
    )


def negativity(value: float) -> float:
    """把 -1..1 的"好坏"转成 0..1 的"有多负面"。"""
    return max(0.0, -value)


#: 表达强度里"对他的态度"占多少，"我自己的心情"占多少。
#:
#: **0.7 / 0.3 是这套设计的关键比例**：态度是跟着 ``channel_user_id`` 走的，
#: 心情是全局的。态度占大头，意味着"在 A 群被某人气到"不会让她对 B 群的朋友
#: 变冷——她只是可能话少一点、或者诚实说一句"今天有点累"。心情差就迁怒所有人，
#: 那不是有情绪，是没分寸。
ATTITUDE_WEIGHT = 0.7
MOOD_WEIGHT = 0.3


class CopingStyle(StrEnum):
    """负面情绪**怎么表现出来**。

    **这一层是第二阶段最重要的新增**。第一版只有"心情"一个变量，于是所有
    负面情绪都被翻译成同一种表达：话变短、语气变硬——用户的原话是
    "回答很生硬，让人感觉氛围很冷"。

    真人不这么表达。烦了会阴阳、会撒娇、会装委屈、会开玩笑拒收；
    **只有真的被冒犯到一定程度才会变冷**。把这条谱系显式建模，
    才能保证"有脾气"不等于"冷场"。
    """

    WARM = "warm"  # 正常
    TEASE_BACK = "tease_back"  # 阴阳回怼，带调侃
    PLAYFUL_COMPLAINT = "playful_complaint"  # 轻松表达不满，不卖惨
    BRIEF_RETORT = "brief_retort"  # 一句话顶回去
    STONEWALL = "stonewall"  # 一段时间不理（极端）


#: 表达策略的阈值（作用在 ``severity`` 上）。
#:
#: 顺序即优先级，见 :func:`decide_coping`。
COPING_BRIEF_THRESHOLD = 0.45
COPING_PLAYFUL_THRESHOLD = 0.26
COPING_TEASE_THRESHOLD = 0.10
#: 态度低到这个程度才考虑彻底不理（配合极端词表，见 ``extremity``）。
COPING_STONEWALL_ATTITUDE = 0.85


def severity(*, attitude: float, mood_valence: float) -> float:
    """这一轮该"冷"到什么程度。0 表示完全正常。"""
    return ATTITUDE_WEIGHT * negativity(attitude) + MOOD_WEIGHT * negativity(mood_valence)


def decide_coping(*, severity_value: float, patience: float, hostility: int = 0) -> CopingStyle:
    """纯函数：给定状态，她这一轮该怎么表现。

    ``hostility`` 是极端词表命中的条数（辱骂 / 威胁 / 性骚扰）。命中 ≥2 条
    才允许进入 ``STONEWALL``——**不能只靠情绪数值**，因为"她心情差"和
    "对方在辱骂她"是两件事，后者必须能在情绪还没崩的时候就被识别。
    """
    if hostility >= 2 or severity_value >= 1.0 - (1.0 - COPING_STONEWALL_ATTITUDE):
        return CopingStyle.STONEWALL
    if severity_value >= COPING_BRIEF_THRESHOLD:
        return CopingStyle.BRIEF_RETORT
    if severity_value >= COPING_PLAYFUL_THRESHOLD and patience <= 0.5:
        return CopingStyle.PLAYFUL_COMPLAINT
    if severity_value >= COPING_TEASE_THRESHOLD:
        return CopingStyle.TEASE_BACK
    return CopingStyle.WARM


#: 注入 prompt 的策略指引。**必须包含"不要用冷场表达情绪"**——
#: 实测发现模型拿到"很不耐烦"这类输入时，最省力的表达就是变短变硬，
#: 不把这条路堵掉，人设里写多少温柔都没用。
COPING_GUIDANCE: dict[CopingStyle, str] = {
    CopingStyle.WARM: "",
    CopingStyle.TEASE_BACK: (
        "你对刚才那件事有点意见，用一句具体、轻松的话说明，但**不要冷下来**。"
        "对方表达难过、压力或道歉时，先接住情绪，不拿他的处境开玩笑，也不说他活该。"
        "不要用「哦」「行吧」「随你」这种冷淡的短句表达不满。"
    ),
    CopingStyle.PLAYFUL_COMPLAINT: (
        "这会儿用一句轻松、具体的话表达不满，不卖惨、不撒娇求关注，也不夸大情绪。"
        "对方表达难过、压力或道歉时，先接住情绪，不拿他的处境开玩笑或说他活该。"
        "不要用冷淡的短句。"
    ),
    CopingStyle.BRIEF_RETORT: (
        "这会儿你没什么耐心，用一句短话划清边界，别说多。"
        "普通昵称打趣仍是玩笑；对方有具体问题就先答，对方道歉或难过就先接住情绪。"
        "不要羞辱、卖惨或用冷场惩罚对方，也不要反复解释自己为什么烦。"
    ),
    CopingStyle.STONEWALL: ("你现在不想再理他。保持沉默，不要回复。"),
}

#: 极端言行词表。命中越多，越不依赖情绪数值直接进入 ``STONEWALL``。
#:
#: **必须词表化而不是让模型自己判断**：让模型决定"这算不算辱骂"，
#: 等于把"要不要冷落一个真人"这种有社交后果的决定交给一个会抽风的组件。
HOSTILITY_MARKERS: tuple[str, ...] = (
    "傻逼",
    "煞笔",
    "sb",
    "去死",
    "死全家",
    "弄死你",
    "杀了你",
    "滚出去",
    "智障",
    "废物",
    "垃圾东西",
    "恶心",
    "婊",
    "妈的",
)


def count_hostility(text: str | None) -> int:
    """极端言行命中条数。空文本返回 0。"""
    if not text:
        return 0
    lowered = text.lower()
    return sum(1 for marker in HOSTILITY_MARKERS if marker in lowered)


def _valence_word(value: float) -> str:
    # 档位必须覆盖**实际可达范围**。可达区间是 [-0.70, 0.65]，而第一版在
    # 负半轴只有一个 -0.12~-0.50 的大档：被怼一次（-0.20）和被怼两次（-0.31）
    # 注入的是同一句话，"她越聊越冷"这件事在 prompt 里根本不存在。
    # 这和第二阶段的第一次校准是同一类错误——**能算出来 ≠ 能表达出来**。
    if value >= 0.40:
        return "心情很好"
    if value >= 0.12:
        return "心情不错"
    if value > -0.12:
        return "心情平稳"
    if value > -0.30:
        return "有点不舒服"
    if value > -0.50:
        return "心里不太舒服"
    return "心情很差"


def _patience_word(value: float) -> str:
    if value <= 0.2:
        return "已经很不耐烦了"
    if value <= 0.4:
        return "有点烦"
    if value <= 0.5:
        return "耐心不多了"
    if value <= 0.6:
        return "耐心一般"
    return "耐心还行"


# ------------------------------------------------------------------ 关系

#: 熟悉度永不下降。**这是刻意与 Replika 相反的**：它的关系强度会衰减，
#: 但"我们聊过三十次"这件事不会因为一周没说话就不算数了。衰减的是温度。
FAMILIARITY_GAIN = 0.05
#: 温度回落到中性的半衰期（一周）。
WARMTH_HALF_LIFE = timedelta(days=7)

#: 态度回落到中性的半衰期。**刻意比温度短得多**：
#:
#: `warmth` 是"我们感情怎么样"（长期，7 天），`attitude` 是"我这会儿烦不烦你"
#: （短期，12 小时）。熟人被连怼两轮，感情几乎不动，但态度明显下行——
#: 这才是熟人之间的真实样子。两者合成一个变量的话，"她对你态度差"
#: 和"她不喜欢你"会被混为一谈。
ATTITUDE_HALF_LIFE = timedelta(hours=12)

#: 各类评价对**态度**的影响（往目标点走，不是增量）。
ATTITUDE_TARGETS: dict[Appraisal, float] = {
    Appraisal.NEUTRAL: 0.0,
    Appraisal.PLEASED: 0.35,
    Appraisal.WARMED: 0.50,
    Appraisal.ANNOYED: -0.45,
    Appraisal.HURT: -0.80,
    Appraisal.TIRED: -0.10,
}
#: 态度吸收比例。
#:
#: **0.35 而不是 0.5**：0.5 时一句道歉就能把连怼三轮的态度从 -0.39 直接
#: 翻到 +0.10——那不是"原谅"，是开关。人在被连怼之后接受道歉，态度会好转
#: 但不会立刻变成正数，得看后面怎么做。
ATTITUDE_ALPHA = 0.35

#: 各类评价对关系温度的影响。比心情小得多：一次不开心不该毁掉关系。
WARMTH_DELTAS: dict[Appraisal, float] = {
    Appraisal.NEUTRAL: 0.0,
    Appraisal.PLEASED: 0.06,
    Appraisal.WARMED: 0.12,
    Appraisal.ANNOYED: -0.05,
    Appraisal.HURT: -0.15,
    Appraisal.TIRED: 0.0,
}


@dataclass(frozen=True, kw_only=True)
class Relationship(ValueObject):
    """她对这个人的印象。**一人一份，跨群与私聊共享**（按 ``channel_user_id``）。

    ``familiarity`` 用增量递减（``gain * (1 - familiarity)``）：第 1 次聊天涨得多，
    第 50 次几乎不涨。否则熟得越来越快，两周就全都"很熟"。

    ``attitude`` 是"这会儿对他什么态度"，与 ``warmth``（长期感情）分开，
    见 :data:`ATTITUDE_HALF_LIFE` 的说明。

    ``stonewalled_until`` 是极端情况下的"暂时不理他"截止时间。**必须有值域**——
    没有出路的单向状态是第一阶段踩过的坑（心情打到地板再也回不来）。
    """

    familiarity: float = 0.0
    warmth: float = 0.0
    attitude: float = 0.0
    interaction_count: int = 0
    last_interaction_at: datetime | None = None
    stonewalled_until: datetime | None = None

    def __post_init__(self) -> None:
        if not 0.0 <= self.familiarity <= 1.0:
            raise InvalidValueError("familiarity 必须在 [0, 1]", value=self.familiarity)
        if not -1.0 <= self.warmth <= 1.0:
            raise InvalidValueError("warmth 必须在 [-1, 1]", value=self.warmth)
        if not -1.0 <= self.attitude <= 1.0:
            raise InvalidValueError("attitude 必须在 [-1, 1]", value=self.attitude)
        if self.interaction_count < 0:
            raise InvalidValueError("interaction_count 不能为负")

    def explain(self, *, now: datetime | None = None) -> str:
        """一句话描述熟络程度与当下态度。同样不报数字。"""
        if self.interaction_count == 0:
            return "第一次说话"
        if self.familiarity >= 0.7:
            base = "很熟了"
        elif self.familiarity >= 0.35:
            base = "聊过几次"
        elif self.familiarity >= 0.1:
            base = "见过几面"
        else:
            base = "还不太熟"
        if self.warmth <= -0.3:
            base = f"{base}，最近有点不愉快"
        elif self.warmth >= 0.3:
            base = f"{base}，挺亲近的"
        # 态度单独说一句：它解释的是"为什么这一轮语气不一样"。
        # 不能省——省了模型只会看到"很熟了"，然后对着一肚子火的场景温柔回复。
        if self.attitude <= -0.5:
            return f"{base}，刚才被他惹了一下，这会儿有点不想理他"
        if self.attitude <= -0.2:
            return f"{base}，刚才被他惹了一下"
        if self.attitude >= 0.5:
            return f"{base}，这会儿挺高兴的"
        return base

    def is_stonewalling(self, *, now: datetime) -> bool:
        return self.stonewalled_until is not None and now < self.stonewalled_until

    def after_interaction(
        self, *, appraisal: Appraisal, now: datetime, hostile: bool = False
    ) -> Relationship:
        gain = FAMILIARITY_GAIN * (1.0 - self.familiarity)
        target = ATTITUDE_TARGETS[appraisal]
        attitude = _clamp(self.attitude + ATTITUDE_ALPHA * (target - self.attitude), -1.0, 1.0)
        stonewalled = self.stonewalled_until
        if hostile:
            stonewalled = now + STONEWALL_DURATION
        elif appraisal is Appraisal.WARMED and self.is_stonewalling(now=now):
            # 对方道歉 / 示好 → 提前解除。**没有这条，stonewall 就是另一个死循环。**
            stonewalled = None
        return Relationship(
            familiarity=_clamp(self.familiarity + gain, 0.0, 1.0),
            warmth=_clamp(self.warmth + WARMTH_DELTAS[appraisal], -1.0, 1.0),
            attitude=attitude,
            interaction_count=self.interaction_count + 1,
            last_interaction_at=now,
            stonewalled_until=stonewalled,
        )

    def settle(self, *, now: datetime) -> Relationship:
        """温度与态度朝 0 回落。**熟悉度不动**——见 ``FAMILIARITY_GAIN`` 的说明。"""
        if self.last_interaction_at is None:
            return self
        elapsed = now - self.last_interaction_at
        return Relationship(
            familiarity=self.familiarity,
            warmth=decay(self.warmth, baseline=0.0, elapsed=elapsed, half_life=WARMTH_HALF_LIFE),
            attitude=decay(
                self.attitude, baseline=0.0, elapsed=elapsed, half_life=ATTITUDE_HALF_LIFE
            ),
            interaction_count=self.interaction_count,
            last_interaction_at=self.last_interaction_at,
            # 到期即清空：**不能让一个过期的 stonewall 一直挂着**，
            # 否则"懒得理他"会变成"永远不理他"。
            stonewalled_until=(self.stonewalled_until if self.is_stonewalling(now=now) else None),
        )


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


#: 极端言行触发的"暂时不理他"时长。
#:
#: 30 分钟是刻意的：短到不至于让一次口角毁掉一天，长到对方能感到"这次真的过了"。
#: **必须有值**——第一阶段踩过的坑就是"状态没有出路"（心情打到地板再也回不来，
#: 于是每一轮都在顶嘴）。任何单向状态都必须自带出口。
STONEWALL_DURATION = timedelta(minutes=30)


def parse_appraisal(raw: object) -> Appraisal:
    """把模型自己报的感觉转成枚举。**认不出就当 neutral**。

    这里不做兜底追问：状态的重要性远低于"把话回出去"，
    为它多花一次调用不值。
    """
    text = str(raw or "").strip().lower()
    for member in Appraisal:
        if member.value == text:
            return member
    return Appraisal.NEUTRAL


# ------------------------------------------------------------------ 反思


class ReflectionScope(StrEnum):
    """反思的归属。**本期只做 PERSON**。

    全局反思（"我最近好像更喜欢聊吃的"）需要跨会话聚合，收益是有的，
    但它同时是最容易说出"我是一个 AI，我注意到用户总是……"这种话的地方，
    在没有度量之前先不做。
    """

    PERSON = "person"
    GLOBAL = "global"


@dataclass(frozen=True, kw_only=True)
class Reflection(ValueObject):
    """一条"她对这段关系的看法"。

    **这是猜测，不是事实**，所以：不进证据池、不进 ``fact_records``、
    注入时明确标注"这是你的猜测"。三者缺一，它就会开始把猜测当记忆引用，
    然后对着用户复述自己编的东西。
    """

    insight: str
    confidence: float
    created_at: datetime
    scope: ReflectionScope = ReflectionScope.PERSON
    source_message_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not 0.0 <= self.confidence <= 1.0:
            raise InvalidValueError("confidence 必须在 [0, 1]", value=self.confidence)


#: 两次反思之间的最小间隔。太密等于每轮都在琢磨对方，那是跟踪不是相处。
REFLECTION_MIN_INTERVAL = timedelta(hours=3)
#: 每天最多反思几次。**这是成本闸**：每次反思是一次额外模型调用。
REFLECTION_DAILY_CAP = 3
#: 至少要有这么多条新消息才值得反思，否则只是在重复上一次的结论。
REFLECTION_MIN_NEW_MESSAGES = 12
#: 一次反思最多产出几条。多了 prompt 塞不下，也记不住。
REFLECTION_MAX_PER_ROUND = 2
#: 一条反思的最大字数。超了说明模型在写作文。
REFLECTION_MAX_CHARS = 60


@dataclass(frozen=True, kw_only=True)
class ReflectionGate:
    """该不该反思。**纯判定**，不做 IO——调用方把数字查好传进来。"""

    now: datetime
    last_at: datetime | None
    today_count: int
    new_messages: int

    def due(self) -> bool:
        if self.today_count >= REFLECTION_DAILY_CAP:
            return False
        if self.new_messages < REFLECTION_MIN_NEW_MESSAGES:
            return False
        if self.last_at is None:
            return True
        return self.now - self.last_at >= REFLECTION_MIN_INTERVAL


def clean_insights(raw: object) -> tuple[str, ...]:
    """清洗模型给的反思条目。

    三道过滤，每一道都对应一类实际会出现的坏输出：

    * 空/非字符串 → 丢；
    * 超长 → 截断（反思应该是"一句判断"，不是段落）；
    * 以"作为一个 AI"这类自我暴露开头 → 整条丢。这种句子一旦进了
      prompt，下一轮回复就会开始用那种腔调说话。
    """
    if not isinstance(raw, list):
        return ()
    banned = ("作为一个ai", "作为ai", "作为人工智能", "作为一个语言模型", "我是ai", "我是机器人")
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        text = " ".join(item.split())
        if not text:
            continue
        if any(marker in text.lower() for marker in banned):
            continue
        cleaned.append(text[:REFLECTION_MAX_CHARS])
        if len(cleaned) >= REFLECTION_MAX_PER_ROUND:
            break
    return tuple(cleaned)
