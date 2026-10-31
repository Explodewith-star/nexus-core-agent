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

    传入偏移而不是时区对象：``ZoneInfo`` 要读 tzdata，那是 IO。
    领域层只接受朴素算术，"现在几点"由调用方按配置算好。
    """
    local_hour = (now.hour + utc_offset_hours) % 24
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


#: 每种评价对（valence, arousal, patience）的增量。
#:
#: **这几个数字是校准出来的，不是拍出来的。** 第一版取 0.08~0.18，真模型探针
#: 连跑四轮（起哄 → 冒犯 → 冒犯 → 道歉）后发现注入给模型的「此刻的你」
#: **四轮逐字相同**——因为累积变化从没跨过描述档位，注入等于空气：四轮回复
#: 的差异全部来自对话内容本身，跟"她有没有被气到"毫无关系。
#: 现在按"两轮明显挑衅必须换一档"反推：单轮要能推动约 0.2~0.3。
APPRAISAL_DELTAS: dict[Appraisal, tuple[float, float, float]] = {
    Appraisal.NEUTRAL: (0.0, 0.0, 0.0),
    Appraisal.PLEASED: (0.14, 0.10, 0.04),
    Appraisal.WARMED: (0.16, -0.02, 0.10),
    Appraisal.ANNOYED: (-0.12, 0.12, -0.18),
    Appraisal.HURT: (-0.30, 0.12, -0.30),
    Appraisal.TIRED: (-0.06, -0.16, -0.10),
}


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


#: 各维度的回归半衰期。数值来自"人多久能缓过来"的常识，不是调出来的：
#: 情绪几小时、耐心一小时半。
#:
#: **耐心必须比心情修得快得多**。心情是全局的（一个 Agent 只有一份），
#: 而挑衅是**某个人**给的。耐心若和心情一样慢，一个人在群里连怼两句，
#: 接下来一小时她对所有人都没耐心——那不是"有情绪"，是迁怒，
#: 而且从外部看就是"她突然莫名其妙地凶"。90 分钟半衰期让这种污染
#: 天然有界，同时又不至于"转身就忘"。
VALENCE_HALF_LIFE = timedelta(hours=6)
AROUSAL_HALF_LIFE = timedelta(hours=3)
PATIENCE_HALF_LIFE = timedelta(minutes=90)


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


def feel(mood: Mood, appraisal: Appraisal) -> Mood:
    """把这一轮的评价叠到心情上。

    **不再对增量做额外裁剪**：``appraisal`` 已经是闭集，增量表是我们自己写的
    常量，没有"模型报了个夸张值"这条路可走。真正的边界由 ``Mood`` 的三个
    取值区间（以及 DB 的 CHECK 约束）兜住。
    """
    dv, da, dp = APPRAISAL_DELTAS[appraisal]
    return Mood(
        valence=_clamp(mood.valence + dv, -1.0, 1.0),
        arousal=_clamp(mood.arousal + da, 0.0, 1.0),
        patience=_clamp(mood.patience + dp, 0.0, 1.0),
    )


def _valence_word(value: float) -> str:
    if value >= 0.45:
        return "心情很好"
    if value >= 0.15:
        return "心情不错"
    if value > -0.15:
        return "心情平稳"
    if value > -0.45:
        return "心里不太舒服"
    return "心情很差"


def _patience_word(value: float) -> str:
    if value <= 0.2:
        return "已经很不耐烦了"
    if value <= 0.4:
        return "有点烦"
    if value <= 0.6:
        return "耐心一般"
    return "耐心还行"


# ------------------------------------------------------------------ 关系

#: 熟悉度永不下降。**这是刻意与 Replika 相反的**：它的关系强度会衰减，
#: 但"我们聊过三十次"这件事不会因为一周没说话就不算数了。衰减的是温度。
FAMILIARITY_GAIN = 0.05
#: 温度回落到中性的半衰期（一周）。
WARMTH_HALF_LIFE = timedelta(days=7)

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
    """她对这个人的印象。一人一份，跨会话。

    ``familiarity`` 用增量递减（``gain * (1 - familiarity)``）：第 1 次聊天涨得多，
    第 50 次几乎不涨。否则熟得越来越快，两周就全都"很熟"。
    """

    familiarity: float = 0.0
    warmth: float = 0.0
    interaction_count: int = 0
    last_interaction_at: datetime | None = None

    def __post_init__(self) -> None:
        if not 0.0 <= self.familiarity <= 1.0:
            raise InvalidValueError("familiarity 必须在 [0, 1]", value=self.familiarity)
        if not -1.0 <= self.warmth <= 1.0:
            raise InvalidValueError("warmth 必须在 [-1, 1]", value=self.warmth)
        if self.interaction_count < 0:
            raise InvalidValueError("interaction_count 不能为负")

    def explain(self) -> str:
        """一句话描述熟络程度。同样不报数字。"""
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
            return f"{base}，最近有点不愉快"
        if self.warmth >= 0.3:
            return f"{base}，挺亲近的"
        return base

    def after_interaction(self, *, appraisal: Appraisal, now: datetime) -> Relationship:
        gain = FAMILIARITY_GAIN * (1.0 - self.familiarity)
        return Relationship(
            familiarity=_clamp(self.familiarity + gain, 0.0, 1.0),
            warmth=_clamp(self.warmth + WARMTH_DELTAS[appraisal], -1.0, 1.0),
            interaction_count=self.interaction_count + 1,
            last_interaction_at=now,
        )

    def settle(self, *, now: datetime) -> Relationship:
        """温度朝 0 回落。**熟悉度不动**——见 ``FAMILIARITY_GAIN`` 的说明。"""
        if self.last_interaction_at is None:
            return self
        return Relationship(
            familiarity=self.familiarity,
            warmth=decay(
                self.warmth,
                baseline=0.0,
                elapsed=now - self.last_interaction_at,
                half_life=WARMTH_HALF_LIFE,
            ),
            interaction_count=self.interaction_count,
            last_interaction_at=self.last_interaction_at,
        )


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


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
