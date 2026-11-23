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
from collections.abc import Sequence
from dataclasses import dataclass

#: 称呼里要剥掉的字符：空白（含 U+2005 那种细空格）、开头结尾的 @、引号、书签符。
_ALIAS_STRIP = re.compile(r"[\s\u2000-\u200b@\"'「」『』《》<>:：,，。！？!?]+")

#: 称呼最长长度。真人昵称很少超过 12 字；再长基本是句子，不是称呼。
_MAX_ALIAS = 12

#: 最少长度。**单字不当称呼**：`我是鱼` 里的「鱼」、`叫我呢` 里的「呢」都是残句，
#: 绑上去就会让她把动词或语气词当人名喊。
_MIN_ALIAS = 2

#: 含这些片段的不是称呼，是句子碎片。
#: `这是怎么回事` / `这是啥意思` 这类问句在群里每分钟都有，
#: 而它们只差一个 `@` 就会被绑到别人头上。
_NOT_A_NAME_CONTAINS = (
    "怎么",
    "什么",
    "啥",
    "谁",
    "哪",
    "为啥",
    "多少",
    "时候",
    "回事",
    "意思",
    "谐音",
    "缩写",
    "名字",
)

#: 称呼前的第二人称：`这位是你洋哥` → `洋哥`。
#: 不剥掉会存成「你洋哥」，`who_is(洋哥)` 反而查不到。
_LEADING_PRONOUNS = "你我他她您"

#: `我是X` 里的 X 不能以这些动词/副词开头：`我是说真的` `我是觉得` 都是句子，
#: 不是自报姓名。代词也要挡：`我是你的主人` 会被切成「你的主人」。
_NOT_A_NAME_PREFIX = frozenset("说想在是不有来去要会能已让给对跟和与很挺太更你我他她您")

#: `我是X` 里的 X 也不能这样结尾：`我是卖保险的` 是身份描述，不是称呼。
_NOT_A_NAME_SUFFIX = frozenset("的地得了吗呢吧啊")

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
    if len(alias) < _MIN_ALIAS or alias in _NOT_AN_ALIAS:
        return False
    return not any(fragment in alias for fragment in _NOT_A_NAME_CONTAINS)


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
#
# 覆盖范围按真机原话定，而不是按语法想当然。2026-11-23 复盘三条真实介绍，
# 旧规则**一条都没认出来**：
#   「给你介绍一下 这是萝莉 你可以叫他少萝 你可以可以叫他宝宝 @茶云」
#   「给你隆重介绍一下 补录姐是 @Blue 你也可以称之为Blue姐」
#   「我是松洋，你也可以叫我孬蛋，肥鱼师傅」
# 共同点：名字都夹在长句中间，而且自报（我是X / 叫我X）根本没被实现。

#: 名字在什么地方结束。称呼后面接的常是标点、空白，或「你/我/他/也/就/可以」这类继续词，
#: 以及「不/没/别」这类否定（「我是肥鱼不是小猪」里的名字是「肥鱼」）。
#: 用**惰性匹配 + 前瞻**而不是贪婪匹配：`我是松洋你也可以叫我孬蛋`（没标点）时，
#: 贪婪会把整句吞成一个 12 字"名字"。
_NAME_END = (
    r"(?=[\s，,。！？!?、：:]|你|我|他|她|您|也|就|都|可以|但是|然后|"
    r"不|没|别|才|又|再|还|吧|啊|呀|哦|嘛|哈|$)"
)
_NAME = rf"(?P<alias>[^\s，,。！？!?、：:]{{1,12}}?){_NAME_END}"

#: 「这位就是 X」「这是 X」「他就是 X」
_POINT_AT = (
    re.compile(rf"(?:这位|那位|这个|那个|这人|那人|这|那)(?:就)?是\s*{_NAME}"),
    re.compile(rf"(?:他|她)(?:就)?是\s*{_NAME}"),
)

#: 「叫他 Y」「可以喊他 Y」「称之为 Y」——介绍**别人**
_CALL_HIM = (
    re.compile(rf"(?:可以|就|以后|都)?(?:叫|喊)(?:他|她|ta|TA)\s*{_NAME}"),
    re.compile(rf"(?:称之为|称作)\s*{_NAME}"),
)

#: 「我是 X」「我叫 X」——自报姓名，绑定对象是**说话人自己**，不是被 @ 的人。
_SELF_INTRO = re.compile(rf"(?:我是|我叫|我名字叫|本人叫)(?!什么|谁|怎么|说|想|觉得){_NAME}")

#: 「可以叫我 Y」「以后大家叫我 Y」。
#:
#: **只在整句基本就是这句话时才算命名**（``_CALL_ME_STANDALONE``）；
#: 免费形态 ``_CALL_ME`` 只在有旁证时采用——中文里「叫我X」和「（他）叫我去X」完全同形。
#: 真机历史跑一遍就抽出过「打联盟」「去呢」「通宵打LOL上分的」这类假称呼，
#: 来源分别是「兄弟天天叫我打联盟」「叫我去呢」「不是你叫我通宵打LOL上分的」。
_CALL_ME = re.compile(r"(?:可以|请)?叫我\s*" + _NAME)

#: 整句命名：`叫我蛋哥` / `以后大家叫我老鹅` / `就叫我小明就行`。
_CALL_ME_STANDALONE = re.compile(
    r"^(?:(?:以后|之后|大家|你们|大伙|各位|群友|兄弟们|姐妹们|都|就|可以|请|再|也|现在|直接)\s*)*"
    rf"叫我\s*{_NAME}(?:就好|就行|就可以了|好了|吧)?[。！!，,~～]*$"
)

#: 「X 就是 Y」「X 也叫 Y」——两条别名互指
_EQUIVALENT = re.compile(
    r"(?P<left>[^\s，,。！？!?：:]{1,12})\s*(?:就是|也叫|又叫|也叫作)\s*"
    rf"(?P<right>[^\s，,。！？!?、：:]{{1,12}}?){_NAME_END}"
)


def _collected(patterns: tuple[re.Pattern[str], ...], body: str) -> tuple[str, ...]:
    """按**在原文里出现的先后**返回称呼，避免结果顺序取决于规则表顺序。"""
    located: list[tuple[int, str]] = []
    for pattern in patterns:
        for match in pattern.finditer(body):
            alias = normalize_alias(match.group("alias"))
            if alias[:1] in _LEADING_PRONOUNS and is_alias(alias[1:]):
                alias = alias[1:]
            if is_alias(alias):
                located.append((match.start("alias"), alias))
    located.sort()
    return tuple(dict.fromkeys(alias for _, alias in located))


def introduced_aliases(text: str) -> tuple[str, ...]:
    """从一句话里认出**别人**的新称呼。

    只返回称呼本身，不返回"指向谁"——一句里可能同时出现"被介绍的人"（用 ``@``
    标出的 wxid）和"新称呼"，配对本就在调用方手里（``mentions`` 给出
    channel_user_id）。这一层只负责切词。

    刻意**不**处理"某说 X 是他朋友"这类第三人陈述：那是关系推断，不是介绍。
    """
    body = (text or "").strip()
    if not body:
        return ()
    return _collected((*_POINT_AT, *_CALL_HIM), body)


def self_aliases(text: str, *, known_names: Sequence[str] = ()) -> tuple[str, ...]:
    """从一句话里认出**说话人自己**的称呼（``我是松洋`` / ``叫我孬蛋``）。

    与 :func:`introduced_aliases` 分开，是因为绑定对象不同：这里绑到 ``sender``，
    那边绑到本条消息 ``@`` 到的人。混在一起会把"我是松洋"记到别人头上。

    **``我是X`` 必须有旁证才收**（``known_names``，通常传渠道给的昵称/备注）：
    「我是急性子」「我是你的主人」「我是说真的」在中文里和「我是松洋」形状一样，
    只靠句式分不开。真机跑一遍历史消息就抽出「你的主人」「上级让」这类假称呼——
    一旦绑上，她就会拿它去称呼人。``叫我X`` 是显式命名，不需要旁证。
    """
    body = (text or "").strip()
    if not body:
        return ()
    corroborated = tuple(name for name in known_names if name)
    located: list[tuple[int, str]] = []

    def accept(match: re.Match[str]) -> None:
        alias = normalize_alias(match.group("alias"))
        if not is_alias(alias):
            return
        if alias[0] in _NOT_A_NAME_PREFIX or alias[-1] in _NOT_A_NAME_SUFFIX:
            return
        located.append((match.start("alias"), alias))

    def corroborates(alias: str) -> bool:
        # 和渠道给的名字互相包含才算旁证：`孬蛋` ⊂ `李孬蛋`。
        return any(alias in name or name in alias for name in corroborated)

    # 整句就是「叫我X」：显式命名，不需要旁证。
    standalone = _CALL_ME_STANDALONE.fullmatch(body)
    if standalone is not None:
        accept(standalone)
    else:
        # 句子中间的「叫我X」「我是X」都必须有旁证：
        # 「（他）叫我去X」「我是急性子」和真正的命名在字面上分不开。
        for pattern in (_CALL_ME, _SELF_INTRO):
            for match in pattern.finditer(body):
                alias = normalize_alias(match.group("alias"))
                if corroborates(alias):
                    accept(match)
    located.sort()
    return tuple(dict.fromkeys(alias for _, alias in located))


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
