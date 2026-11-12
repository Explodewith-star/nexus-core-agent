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
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta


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


def is_sticker_request(text: str | None) -> bool:
    """对方是不是**明确在要一个表情**。

    命中时：这一轮不受"同一张 1 小时 2 次 / 间隔 5 分钟"限制，
    且提示词里明确要求"必须配一张"。理由很简单——用户点单时，
    频率控制的目标（显得自然）要让位给"别让用户觉得它做不到"。
    """
    if not text:
        return False
    body = text.strip()
    if not body or _NEGATIVE.search(body):
        return False
    return bool(
        _REQUEST_BEFORE.search(body)
        or _REQUEST_AFTER.search(body)
        or _REQUEST_IMPLICIT.search(body)
    )
