"""表情（收藏表情）的使用规则：什么时候允许发同一张、怎么判断"对方明确要表情"。

**为什么单独一层**：这两件事都是**纯判断**，不读时钟、不查库，所以可以逐条回放。
历史上的教训是反过来的——第一版把"最近 N 条别重复"写在生成器实例的内存 deque 里，
结果是 ① 计入的是"生成次数"（含被证据门禁打回后重生成的那几次）；
② 活跃群里 6 条回复只覆盖 6 分钟，等于没闸；③ 进程一重启就清零。
2026-11-12 实测：同一张表情占当天全部表情的 4/7，用户肉眼可见。

**现在的规则（2026-11-12 按产品口径定）**：

* 同一张表情 **1 小时内最多 2 次**；
* 同一张表情两次之间 **至少隔 5 分钟**；
* 对方**明确要求发表情**时，以上两条都不生效——那是被点单，不是她自觉。
  真实事故：用户连着两次说「发张别的表情包」「发一张吧 求你了」，她两次都只回了文字，
  还说「我这就这点库存」「发了发了」——闸门静默清空了 sticker 字段，模型不知道自己被拦了，
  于是替拦截编了个理由。

**2026-11-20 追加（旧规则的一个漏洞）**：「换一张 这张你发的太多了」被上面的
"点单"判据吃掉，于是同一张在 2 分钟内又发了一次。**抱怨重复不是点单**：
它要的是"换一张"，而点单分支恰恰放开了同张限制。现在分三档（见 :class:`StickerAsk`）：

* ``ORDER``：要一张表情——必须发，可以不换；
* ``COMPLAINT``：嫌重复——必须发，而且**必须换**（排练除刚发那张）；
* ``NONE``：没提表情——照旧受频率闸约束。

同时"被拦"不再靠事后丢弃：不可用的编号在**构造提示词时**就从候选里剔除
（:func:`blocked_ids`），模型挑不到就不会再替拦截编故事；点单/抱怨轮次里模型
仍挑到被排掉的编号时，用 :func:`least_recently_used` 换成最久没用过的那张。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum


#: 一次表情使用记录。``at`` 是**真正发出去**的时间（来自 outbox），不是生成时间。
@dataclass(frozen=True, kw_only=True)
class StickerUse:
    md5: str
    at: datetime


@dataclass(frozen=True, kw_only=True)
class StickerRule:
    """频率口径。**按"同一张"计，不按总量计**。"""

    same_per_hour: int = 2
    same_min_gap: timedelta = timedelta(minutes=5)

    def __post_init__(self) -> None:
        if self.same_per_hour <= 0:
            raise ValueError("same_per_hour 必须为正")
        if self.same_min_gap < timedelta(0):
            raise ValueError("same_min_gap 不能为负")


def admits(
    uses: list[StickerUse] | tuple[StickerUse, ...],
    *,
    md5: str,
    now: datetime,
    rule: StickerRule,
) -> bool:
    """这一张现在还能不能发。

    只统计**同一张**：换一张不受影响——「别老发这一张」的诉求是多样性，
    不是"少发表情"。总量频率另外由 ``sticker_min_reply_gap`` 管。
    """
    if not md5:
        return False
    same = [use.at for use in uses if use.md5 == md5 and use.at <= now]
    if not same:
        return True
    within_hour = [at for at in same if now - at < timedelta(hours=1)]
    if len(within_hour) >= rule.same_per_hour:
        return False
    # 最近一次同张距现在太近：连着发同一张是最明显的"库存告急"信号。
    return now - max(same) >= rule.same_min_gap


#: 表情类名词。
_STICKER_NOUN = r"(?:表情包|表情|梗图|动图|贴图)"
#: "发/来/换/整" 在名词前面：发张表情包、来一个表情、换个表情。
_REQUEST_BEFORE = re.compile(rf"(?:发|来|换|整|找)[^，。！？!?]{{0,8}}{_STICKER_NOUN}")
#: 名词在前面："表情包发一个"，少见但存在。
_REQUEST_AFTER = re.compile(rf"{_STICKER_NOUN}[^，。！？!?]{{0,6}}(?:发|来|换)")
#: 省略名词的口语："发一张吧"「换一张」——上一个话题就是表情时几乎是同一件事。
#: 宁可误判成"要点单"（代价只是这一次不受频率限制），也不要漏判（代价是拒绝用户）。
_REQUEST_IMPLICIT = re.compile(r"(?:再|又|还)?(?:发|换)(?:一|个)?张(?:吧|啊|呀|呗)?")
#: 否定式：「别发表情了」「不要发表情包」。命中就不算"要点单"。
_NEGATIVE = re.compile(r"(?:别|不要|不用|不许|甭)[^，。！？!?]{0,4}(?:发|来|换)")
#: **抱怨重复**：「又发张重复的」「这张你发的太多了」「老是这张」「换一张」。
#:
#: 这一类比"点单"更强：它同时说明"上一张不行"。旧实现把它判成了点单，
#: 而点单分支会**放开**同张频率闸并告诉模型"哪张都行，包括你今天用过的"
#: ——用户说的和系统做的正好相反（2026-11-20 实测：说"换一张"之后 2 分钟
#: 又发了同一张）。
#:
#: **必须提到"表情/图/张"**。只写「你刚才说的重复了」「你发的消息太多了」（在说
#: 文字，不是在说表情）如果也算抱怨，就会被变成"这一轮必须发表情"——把一句
#: 正常的话判成点单，比漏判糟得多。
_STICKER_OBJECT = r"(?:表情包|表情|梗图|贴图|这张|那张|图|张)"
_COMPLAINT_WORD = r"(?:重复|重了|又是?这|老是?这|太多|太频繁|看腻|腻了|换)"
_COMPLAINT = re.compile(
    r"(?:"
    # 表情对象在前：「又发张重复的」「这张你发的太多了」
    rf"{_STICKER_OBJECT}[^，。！？!?]{{0,8}}{_COMPLAINT_WORD}"
    # 抱怨词在前：「又是这个表情」「换个表情」
    rf"|(?:重复|又是?|还是|老是?|换)[^，。！？!?]{{0,6}}{_STICKER_OBJECT}"
    # 独立成句：「换一张」（只认"张"，``换个话题`` 不是表情请求）
    r"|换(?:一)?张"
    r")"
)


class StickerAsk(StrEnum):
    """这一轮对方对表情说了什么。

    三分类而不是布尔：``COMPLAINT`` 与 ``ORDER`` 都要"必须发一张"，但前者
    **必须换一张**。把它们合成一个 ``requested=True``，就会出现"因为被嫌重复
    所以被允许再发同一张"这种自相矛盾的行为。
    """

    NONE = "none"
    ORDER = "order"
    COMPLAINT = "complaint"


def sticker_ask(text: str | None) -> StickerAsk:
    """对方是不是在要表情，以及是不是在**抱怨重复**。

    ``COMPLAINT`` 优先于 ``ORDER``：抱怨里通常也含"发/换"字样，顺序反了就会
    落进"允许用今天用过的"那一支。
    """
    if not text:
        return StickerAsk.NONE
    body = text.strip()
    if not body or _NEGATIVE.search(body):
        return StickerAsk.NONE
    if _COMPLAINT.search(body):
        return StickerAsk.COMPLAINT
    if (
        _REQUEST_BEFORE.search(body)
        or _REQUEST_AFTER.search(body)
        or _REQUEST_IMPLICIT.search(body)
    ):
        return StickerAsk.ORDER
    return StickerAsk.NONE


def is_sticker_request(text: str | None) -> bool:
    """对方这一轮是否**要求**表情（点单或抱怨都算）。

    保留这个布尔入口是给"要不要绕过总量频率闸"用的：两种情形都不该被
    "每三四条才配一次"拦掉。至于"能不能用同一张"，看 :func:`sticker_ask`。
    """
    return sticker_ask(text) is not StickerAsk.NONE


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def blocked_ids(
    uses: list[StickerUse] | tuple[StickerUse, ...],
    *,
    catalog: tuple[str, ...],
    now: datetime,
    rule: StickerRule,
    exclude: frozenset[str] | set[str] = frozenset(),
) -> frozenset[str]:
    """现在**不能发**的那些：已被 ``exclude`` 点名，或过不了同张频次闸。

    **约束要建在选择集上，不是建在结果上**。旧实现是"模型选完再过滤、拦掉就
    静默丢弃"，于是模型不知道自己被拦、还替拦截编了理由（「我这就这点库存」）。
    把不可用的从目录里拿掉，模型物理上挑不到。
    """
    return frozenset(
        md5 for md5 in catalog if md5 in exclude or not admits(uses, md5=md5, now=now, rule=rule)
    )


def admits_globally(
    uses: list[StickerUse] | tuple[StickerUse, ...],
    *,
    md5: str,
    now: datetime,
    per_day: int,
) -> bool:
    """**跨会话**的同一张上限（``per_day`` 次 / 24 小时）。

    为什么单会话的「1 小时 2 次」不够：那个闸只看**这一个会话**。
    她对 A 群发一张、对 B 群发一张、对私聊发一张，三处都合规，而对方在
    「同一天里看到她三次发同一张」——2026-11-25 实测：同一张在 4 个会话里
    累计 72 次，占全部表情的 46%，单会话视角完全看不出问题。

    ``per_day <= 0`` 表示不限（回滚开关）。
    """
    if per_day <= 0:
        return True
    day_ago = now - timedelta(hours=24)
    recent = [use.at for use in uses if use.md5 == md5 and day_ago <= use.at <= now]
    return len(recent) < per_day


def least_recently_used(
    catalog: tuple[str, ...],
    uses: list[StickerUse] | tuple[StickerUse, ...],
    *,
    exclude: frozenset[str] | set[str] = frozenset(),
) -> str:
    """挑一张**最久没用过**的；从没发过的排最前。目录被排空时返回空串。

    只用"多久没用"而不看情绪：换一张的目的是别重复，不是重新挑情绪。
    平局按目录顺序，保证可复现。
    """
    candidates = [md5 for md5 in catalog if md5 not in exclude]
    if not candidates:
        return ""
    last_used: dict[str, datetime] = {}
    for use in uses:
        if use.md5 in candidates:
            last_used[use.md5] = max(last_used.get(use.md5, use.at), use.at)
    return min(candidates, key=lambda md5: (md5 in last_used, last_used.get(md5, _EPOCH)))
