"""记忆谓词的受控词表。

**模型不许自由扩展谓词。** 一旦允许自由发挥，一年后会有几万个拼写不同的
``predicate``（技术栈 / 用的技术 / tech_stack / 技术……），检索全废、画像无法
聚合。设计文档 §9.1 也明确「LLM 不能自由扩展生产图谱 Schema」。

本表面向**微信水群**场景：一个人在这里暴露的多是兴趣爱好、生活状态和个性
标签，而不是职位与任职公司。因此词表刻意偏离「职场档案」。

两个必须区分的语义：

* **标量（SCALAR）**：同一时刻只有一个值，新值取代旧值（``city``、``nickname``）；
* **集合（SET）**：可以有多个值，新元素与已有集合并集（``interest``、``pet``）。

这个分类不是风格问题，是领域不变量逼出来的：``FactLedger`` 规定
「同一 ``(subject, predicate)`` 至多一条 ACTIVE」，所以"他又多了一个爱好"
不能插第二行，只能把整条集合更新成并集。
"""

from __future__ import annotations

import re
from enum import StrEnum

from nexus.shared.domain.errors import InvalidValueError


class Predicate(StrEnum):
    """允许写入记忆的谓词。"""

    # —— 他是谁（标量）
    NICKNAME = "nickname"
    CITY = "city"
    HOMETOWN = "hometown"
    AGE_GROUP = "age_group"
    OCCUPATION = "occupation"

    # —— 他喜欢什么（集合）
    INTEREST = "interest"
    FANDOM = "fandom"
    FAVORITE_FOOD = "favorite_food"
    DISLIKE = "dislike"

    # —— 他的生活
    PET = "pet"
    DAILY_ROUTINE = "daily_routine"
    PLAN = "plan"

    # —— 个性标签（标量）
    MBTI = "mbti"
    ZODIAC = "zodiac"


class ValueKind(StrEnum):
    SCALAR = "scalar"
    SET = "set"


#: 集合型谓词：新值需要与已有值合并，而不是替换。
SET_PREDICATES: frozenset[Predicate] = frozenset(
    {
        Predicate.INTEREST,
        Predicate.FANDOM,
        Predicate.FAVORITE_FOOD,
        Predicate.DISLIKE,
        Predicate.PET,
        Predicate.PLAN,
    }
)

#: 给抽取提示词用的中文说明。写清楚"什么算、什么不算"，比只列名字有效得多。
PREDICATE_HINTS: dict[Predicate, str] = {
    Predicate.NICKNAME: "希望被怎么称呼，如「叫我老张」",
    Predicate.CITY: "现在常驻的城市，如「我在成都」",
    Predicate.HOMETOWN: "老家/籍贯，如「我东北人」",
    Predicate.AGE_GROUP: "年龄段而非精确年龄，如「90 后」「大四」",
    Predicate.OCCUPATION: "职业或身份，如「做前端的」「学生」",
    Predicate.INTEREST: "爱好，如「在学摄影」「喜欢骑行」",
    Predicate.FANDOM: "追的作品/游戏/明星/球队/圈子，如「在追芙莉莲」",
    Predicate.FAVORITE_FOOD: "爱吃的东西，如「重度火锅党」",
    Predicate.DISLIKE: "明确讨厌的东西，如「香菜我不行」",
    Predicate.PET: "养的宠物，含名字与种类，如「养了只橘猫叫年糕」",
    Predicate.DAILY_ROUTINE: "作息习惯，如「我是夜猫子」",
    Predicate.PLAN: "近期计划，如「下个月去日本」",
    Predicate.MBTI: "MBTI 类型，如「我是 INFP」",
    Predicate.ZODIAC: "星座，如「我是天蝎座」",
}


def value_kind(predicate: Predicate) -> ValueKind:
    return ValueKind.SET if predicate in SET_PREDICATES else ValueKind.SCALAR


#: 集合值的分隔符。用中文顿号而不是逗号：值本身常含逗号（"养猫，偶尔养鱼"）。
_SET_SEPARATOR = "、"


def merge_values(existing: str | None, new: str) -> str:
    """集合型谓词的并集。保持已有顺序，新元素追加在后，去重。

    保持顺序是为了"可读"而不是"正确"：``爱好看上去稳定`` 比每次重排更像
    一个人的画像，也让 diff 更容易看。
    """
    items: list[str] = []
    for source in (existing or "", new):
        for raw in source.replace(",", _SET_SEPARATOR).split(_SET_SEPARATOR):
            item = raw.strip()
            if item and item not in items:
                items.append(item)
    return _SET_SEPARATOR.join(items)


#: 绝对不许落进事实值的隐私内容。命中即拒绝整条候选（不产生事实）。
#:
#: 这些一旦入库就是不可逆的隐私风险，而且对聊天毫无用处。注意：命中消息原文
#: 时**不**丢弃候选，只把原文里的敏感片段打码（见 :func:`redact`），否则一句
#: 话里顺带提了手机号就会连带丢掉"我喜欢摄影"这种正常信息。
FORBIDDEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"1[3-9]\d{9}"),  # 手机号
    re.compile(r"\d{17}[\dXx]"),  # 身份证
    re.compile(r"\b\d{16,19}\b"),  # 银行卡
    re.compile(r"(?i)\b(sk-[a-z0-9]{8,}|ghp_[a-z0-9]{8,}|akia[a-z0-9]{12,})\b"),  # 密钥
    re.compile(r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}"),  # IP（可能是内网资产信息）
    re.compile(r"[^\s@]+@[^\s@]+\.[a-z]{2,}", re.IGNORECASE),  # 邮箱
    # 详细地址：行政区划 + 街道 + 门牌。只到城市级不算敏感（那是 city 谓词），
    # 但"四川省成都市武侯区人民路 5 号 3 栋"这种精确到门牌的必须挡。
    re.compile(r"(省|市|区|县|镇|乡).{0,12}(路|街|巷|道|号|栋|单元|室).{0,8}\d"),
)

#: 命中隐私黑名单时的占位符。用固定文本而不是删除，是为了让"这里原本有东西"
#: 这件事在数据里可见——排查时能分清"模型没抽到"和"被拦下了"。
_REDACTED = "«已隐去»"

#: 精确生日与真实姓名不在词表里（``AGE_GROUP`` 只收年龄段），这里额外挡
#: 那些伪装成普通文本的日期。
_BIRTH_DATE = re.compile(r"(19|20)\d{2}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}")


def contains_forbidden(text: str) -> bool:
    """文本是否命中隐私黑名单。"""
    if not text:
        return False
    if any(pattern.search(text) for pattern in FORBIDDEN_PATTERNS):
        return True
    return bool(_BIRTH_DATE.search(text))


def redact(text: str) -> str:
    """把命中的隐私片段替换成占位符。

    为什么是"打码"而不是"整条丢弃"：``text_snippet`` 要落库，不打码就是
    把手机号身份证写进数据库；但这个片段同时是"这条事实从哪来的"的唯一线索。
    因为一句话里顺带提了手机号就丢掉整条消息的抽取结果，会让记忆长期残缺——
    而聊天里联系方式和生活信息本来就会混在同一句里。
    """
    if not text:
        return text
    for pattern in FORBIDDEN_PATTERNS:
        text = pattern.sub(_REDACTED, text)
    return _BIRTH_DATE.sub(_REDACTED, text)


def parse_predicate(raw: str) -> Predicate | None:
    """把模型输出的谓词字符串映射到受控词表。未知值返回 None（丢弃整条候选）。"""
    try:
        return Predicate(raw.strip().lower())
    except ValueError:
        return None


def require_predicate(raw: str) -> Predicate:
    parsed = parse_predicate(raw)
    if parsed is None:
        raise InvalidValueError("未知谓词，不在受控词表内", predicate=raw)
    return parsed


def predicate_menu() -> str:
    """渲染给抽取提示词看的谓词清单。"""
    lines = [
        f"- {predicate.value}（{value_kind(predicate).value}）：{PREDICATE_HINTS[predicate]}"
        for predicate in Predicate
    ]
    return "\n".join(lines)
