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

    # —— 事务事实：**带具体对象**（F1，2026-11-17）
    #
    # 用户要的是「他英雄联盟王者、永劫无间会钩锁百裂、喜欢猫不喜欢狗、吃辣」。
    # 这些事实的键是三维的：人 → 谓词 → **对象（scope）**。老谓词是二维的，
    # 塞不下这一层，只能并集进自由文本——那正是
    # `fandom = 永劫无间·刘练、玩CF、喜欢古月方源` 这条改不掉的 blob 的成因。
    GAME_IDENTITY = "game_identity"
    GAME_RANK = "game_rank"
    GAME_SKILL = "game_skill"
    GAME_PREFERENCE = "game_preference"
    PET_ATTITUDE = "pet_attitude"
    FOOD_PREFERENCE = "food_preference"
    LIFESTYLE_HABIT = "lifestyle_habit"
    PERSON_TRAIT = "person_trait"


class ValueKind(StrEnum):
    SCALAR = "scalar"
    SET = "set"


#: 集合型谓词：新值与已有值**各自成行**，而不是拼进同一个字符串。
#:
#: 并集只会越滚越长，用户说三次"不是刘练"也删不掉——那是 `刘练` 焊死在画像里的直接原因。
SET_PREDICATES: frozenset[Predicate] = frozenset(
    {
        Predicate.INTEREST,
        Predicate.FANDOM,
        Predicate.FAVORITE_FOOD,
        Predicate.DISLIKE,
        Predicate.PET,
        Predicate.PLAN,
        Predicate.GAME_SKILL,
        Predicate.GAME_PREFERENCE,
        Predicate.PET_ATTITUDE,
        Predicate.FOOD_PREFERENCE,
        Predicate.LIFESTYLE_HABIT,
    }
)

#: **必须有 scope** 的谓词：事实脱离对象就没有意义。
#:
#: "会钩锁百裂"不说是哪个游戏等于没说；"王者"不说是哪个游戏就会被安到别的游戏头上
#: （真机上她说过「刘炼在你手里都得喊声哥」）。
SCOPED_PREDICATES: frozenset[Predicate] = frozenset(
    {
        Predicate.GAME_IDENTITY,
        Predicate.GAME_RANK,
        Predicate.GAME_SKILL,
        Predicate.GAME_PREFERENCE,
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
    # —— 事务事实（必须带 scope：哪个游戏 / 哪个生活领域）
    Predicate.GAME_IDENTITY: "在某个游戏里的身份（昵称/ID/区服），如「我永劫里叫榴莲」",
    Predicate.GAME_RANK: "某个游戏的段位，如「我英雄联盟王者」",
    Predicate.GAME_SKILL: "某个游戏里会的招式/技巧，如「永劫刚学会钩锁百裂」",
    Predicate.GAME_PREFERENCE: "爱玩/不爱玩哪个游戏，如「我不玩原神」",
    Predicate.PET_ATTITUDE: "对某种动物的态度，如「喜欢猫不喜欢狗」",
    Predicate.FOOD_PREFERENCE: "口味偏好，如「无辣不欢」「不吃香菜」",
    Predicate.LIFESTYLE_HABIT: "生活习惯，如「早上跑步」「晚上打游戏」",
    Predicate.PERSON_TRAIT: "性格自述，如「我比较内向」",
}


def scope_required(predicate: Predicate) -> bool:
    """这条事实必须带 scope 吗（"哪个游戏"）。"""
    return predicate in SCOPED_PREDICATES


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


#: 旧谓词 → 现行谓词。**同一件事只能有一个名字**。
#:
#: ``favorite_food`` 与 ``food_preference`` 在词表里并存过一段时间，于是真机上同一件事
#: 存成了四条（胡辣汤配油饼 / 小油条 / 油条泡胡辣汤 + ``favorite_food=油条``），
#: 渲染出来就像她在数清单。写入侧统一归一，读取侧仍能读到旧行。
LEGACY_PREDICATES: dict[str, Predicate] = {
    "favorite_food": Predicate.FOOD_PREFERENCE,
    "favorite_drink": Predicate.FOOD_PREFERENCE,
}


def parse_predicate(raw: str) -> Predicate | None:
    """把模型输出的谓词字符串映射到受控词表。未知值返回 None（丢弃整条候选）。"""
    needle = raw.strip().lower()
    legacy = LEGACY_PREDICATES.get(needle)
    if legacy is not None:
        return legacy
    try:
        return Predicate(needle)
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


#: scope 的同义词表（代码常量，**不由模型生成**）。
#:
#: scope 是**查询键**：让模型决定"英雄联盟和 LOL 是不是同一个"，就会出现
#: 库里存的是"LOL 王者"、而用户问"英雄联盟什么段位"查不出来自己。
_SCOPE_SYNONYMS: dict[str, str] = {
    "lol": "英雄联盟",
    "leagueoflegends": "英雄联盟",
    "撸啊撸": "英雄联盟",
    "naraka": "永劫无间",
    "narakabladepoint": "永劫无间",
    "永劫": "永劫无间",
    "csgo": "CS2",
    "cs2": "CS2",
    "genshin": "原神",
    "honkai": "崩坏",
}

_SCOPE_STRIP = re.compile(r"[\s\u3000]+")


def normalize_scope(raw: str) -> str:
    """scope 归一化：去空白、转小写查同义表、**未命中保留原写法**。

    未命中时不猜：保留原写法并落库，下次遇到近义写法由人工补表。
    让模型自己合并同义字，等于把查询键交给概率。
    """
    cleaned = _SCOPE_STRIP.sub("", (raw or "").strip())
    if not cleaned:
        return ""
    key = cleaned.lower()
    if key in _SCOPE_SYNONYMS:
        return _SCOPE_SYNONYMS[key]
    return cleaned[:24]
