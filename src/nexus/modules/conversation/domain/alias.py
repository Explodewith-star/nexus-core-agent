"""人物称呼（别名）的归一化与"介绍动作"识别。

**为什么需要这一层**：真机上（2026-11-18 09:22）群里说「这位就是松洋师傅，
除此之外你可以叫他孬蛋」，当轮她认得；10:02 换个会话问「李孬蛋是谁」，
她答「没听过这号人」。因为**"孬蛋 = 松洋师傅 = 某个 wxid"这件事没有任何落点**，
只留在那一轮的上下文里。

这一层只做两件确定性的事：把称呼归一化、从一句话里认出"谁被叫什么"。
不做语义推断、不猜关系——群里一段记录七八个人，从混在一起的文本推关系必然张冠李戴，
而错的关系判断会进 Prompt 影响所有人。

纯函数：不读时钟（``now`` 显式传入）、不查库、只返回值对象。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: 称呼里要剥掉的字符：空白（含 U+2005 那种细空格）、开头结尾的 @、引号、书签符。
_ALIAS_STRIP = re.compile(r"[\s\u2000-\u200b@\"'「」『』《》<>:：,，。！？!?]+")

#: 称呼最长长度。真人昵称很少超过 12 字；再长基本是句子，不是称呼。
_MAX_ALIAS = 12

#: 不能当称呼的词：代词、语气词、以及"我/你"这种指代。
_NOT_AN_ALIAS = frozenset(
    {
        "我",
        "你",
        "他",
        "她",
        "它",
        "我们",
        "你们",
        "他们",
        "她们",
        "这个",
        "那个",
        "这位",
        "那位",
        "这人",
        "那人",
        "大家",
        "各位",
        "谁",
        "什么",
        "哪儿",
        "哪里",
        "啥",
        "吗",
        "呢",
        "吧",
        "啊",
    }
)


def normalize_alias(raw: str) -> str:
    """把一句称呼归一化成查询键。

    只做**机械**归一（去空白/标点/@），不做同音、不做近义——
    "松洋师傅" 与 "洋哥" 是两条别名，由介绍动作把它们指向同一个人，
    而不是靠猜测它们"听起来像"。
    """
    cleaned = _ALIAS_STRIP.sub("", raw or "")
    return cleaned[:_MAX_ALIAS]


def is_alias(raw: str) -> bool:
    alias = normalize_alias(raw)
    return bool(alias) and alias not in _NOT_AN_ALIAS and len(alias) >= 1


@dataclass(frozen=True, slots=True)
class AliasBinding:
    """一条"某个称呼指向某个渠道用户"的事实。"""

    alias: str
    """归一化后的称呼。"""
    channel_user_id: str
    """指向谁。用渠道 ID 而不是 person_id：persons 目前是 1:1 回填，
    跨渠道合并尚未发生；挂渠道 ID 不阻塞将来合并（合并时一次 UPDATE 即可）。"""


# ── 介绍动作识别 ─────────────────────────────────────────────────────────────
#
# 全部是确定性句式。宁可漏认（不记），也不要错认：
# 错认的后果是"她在 A 群把人叫错了，而且一直错下去"。

#: 「这位就是 X」「这是 X」「他就是 X」「这个是我同事 X」
_POINT_AT = (
    re.compile(r"(?:这位|那位|这个|那个|这人|那人)(?:就)?是\s*(?P<alias>[^\s，,。！？!?]{1,12})"),
    re.compile(r"(?:他|她)(?:就)?是\s*(?P<alias>[^\s，,。！？!?]{1,12})"),
)

#: 「可以叫他 Y」「叫他 Y 就行」「你可以喊他 Y」
_CALL_HIM = re.compile(
    r"(?:可以|就|以后)?(?:叫|喊)(?:他|她|ta|TA)\s*(?P<alias>[^\s，,。！？!?]{1,12})"
)

#: 「X 就是 Y」「X 也叫 Y」——两条别名互指
_EQUIVALENT = re.compile(
    r"(?P<left>[^\s，,。！？!?：:]{1,12})\s*(?:就是|也叫|又叫|也叫作)\s*"
    r"(?P<right>[^\s，,。！？!?]{1,12})"
)


def introduced_aliases(text: str) -> tuple[str, ...]:
    """从一句话里认出"新称呼"。

    只返回**称呼本身**，不返回"指向谁"——因为一句话里可能同时出现
    "被介绍的人"（用 ``@`` 标出的 wxid）和"新称呼"，配对本就在调用方手里
    （``mentions`` 给出 channel_user_id）。这一层只负责切词。

    刻意**不**处理"某说 X 是他朋友"这类第三人陈述：那是关系推断，不是介绍。
    """
    body = (text or "").strip()
    if not body:
        return ()
    found: list[str] = []
    for pattern in (*_POINT_AT, _CALL_HIM):
        for match in pattern.finditer(body):
            alias = normalize_alias(match.group("alias"))
            if is_alias(alias) and alias not in found:
                found.append(alias)
    return tuple(found)


def equivalent_pairs(text: str) -> tuple[tuple[str, str], ...]:
    """「X 就是 Y」这类等价说法，返回左右两侧的称呼对。

    调用方拿到对之后，若左右两侧各能解析到人，就把它们绑成互为别名。
    """
    body = (text or "").strip()
    if not body:
        return ()
    pairs: list[tuple[str, str]] = []
    for match in _EQUIVALENT.finditer(body):
        left = normalize_alias(match.group("left"))
        right = normalize_alias(match.group("right"))
        if is_alias(left) and is_alias(right) and left != right:
            pairs.append((left, right))
    return tuple(pairs)
