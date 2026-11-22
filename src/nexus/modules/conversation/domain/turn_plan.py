"""会话级"这一轮该回哪条"的规划：**水平触发 + 合并（conflation）**。

**为什么要这一层**：现在的任务是**边沿触发**的——每来一条消息就建一个
``reply`` 任务，按 ``occurred_at`` 升序排队、同会话串行。入站速度一超过
消化速度，队列就无界增长，她永远在答最旧的那条。2026-11-20 实测：46 分钟
262 条消息、233 个任务，决策延迟从 13 秒单调涨到 593 秒，群安静后她还在
补 09:5x 的话。

标准做法是反过来：**只关心"会话此刻的状态"**（level-triggered），并允许
**合并**——同一会话攒下的未决策消息里只挑一个轮次，其余明确记为
"看过了，不单独回"（与 W5 的 ``merged_overflow`` 同性质，绝不静默丢弃）。

本模块只做**规划**，纯函数、不读时钟、不查库：
``候选消息 + 现在几点`` → ``回哪条 / 并进来哪些 / 哪些只记一笔``。
影子模式先只看它算出什么，等 direct 漏回率为 0 再切真跑。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError

#: 硬指向消息（@她 / 引用她 / 私聊）仍然值得回的最大年龄。
#:
#: 真人迟到两三分钟还合理；再久就是"装死"或者"话题早翻篇了"。
#: 取值与 L2 的 ``DIRECTED_FOLLOWUP_WINDOW`` 同源——两者都在回答
#: "多久之内算还在跟她说话"，分开命名是因为一个管提权、一个管取哪条。
FRESH_DIRECTED_WINDOW = timedelta(seconds=180)

#: 没人点她时的最大年龄。超过就当作"这一阵子没人跟她说话"。
#:
#: 比硬指向更紧：群里的话题翻得比一对一快得多，五分钟前的闲扯回过去
#: 只会让人莫名其妙。
FRESH_AMBIENT_WINDOW = timedelta(seconds=90)


class TurnPlanReason(StrEnum):
    EMPTY = "empty"
    """没有候选消息。"""

    DIRECTED = "directed"
    """有仍然新鲜的硬指向消息——先回最早的它（"我问了要回"不能丢）。"""

    LATEST = "latest"
    """没人点她：只接最新的一段，更早的作为上下文并入或明确记为不单独回。"""

    ALL_STALE = "all_stale"
    """全部过期：这一轮不开口，全部记一笔。"""


@dataclass(frozen=True, kw_only=True)
class TurnCandidate(ValueObject):
    """一条未决策消息在规划眼里的样子。

    只带规划需要的字段：正文、内容类型、配额都不参与"回哪条"的判断。
    """

    message_id: str
    sender_id: str
    occurred_at: datetime
    directed: bool = False
    channel_sequence: int | None = None


@dataclass(frozen=True, kw_only=True)
class TurnPlan(ValueObject):
    """这一轮怎么处理。**``supersede_ids`` 必须逐条留痕**，不是丢弃。"""

    reason: TurnPlanReason
    target_message_id: str | None = None
    include_ids: tuple[str, ...] = ()
    supersede_ids: tuple[str, ...] = ()
    details: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.target_message_id is None and self.include_ids:
            raise InvalidValueError("没有目标时不应包含消息")
        if self.target_message_id is not None and self.target_message_id not in self.include_ids:
            raise InvalidValueError("目标必须在批内")
        overlap = set(self.include_ids) & set(self.supersede_ids)
        if overlap:
            raise InvalidValueError("同一条消息不能既并入又作废", ids=sorted(overlap))


def _order_key(item: TurnCandidate) -> tuple[datetime, int, str]:
    """与仓储层完全一致的定序键（``occurred_at, channel_sequence, message_id``）。"""
    return (
        item.occurred_at,
        item.channel_sequence if item.channel_sequence is not None else -1,
        item.message_id,
    )


def plan_turn(
    candidates: tuple[TurnCandidate, ...] | list[TurnCandidate],
    *,
    at: datetime,
    directed_window: timedelta = FRESH_DIRECTED_WINDOW,
    ambient_window: timedelta = FRESH_AMBIENT_WINDOW,
    max_batch: int = 5,
) -> TurnPlan:
    """算出"这一轮回哪条、并进哪些、哪些只记一笔"。

    三条规则（每条都有明确理由）：

    1. **新鲜的硬指向最优先，且取最早的那一条**。这是唯一"对方明确在等"的
       情形，不能因为后面来了十句闲聊就把她的提问饿死；取最早而不是最新，
       是因为提问之间的先后有意义（先问的问题先答）。
    2. **没人点她就只接最新的一段**（conflation）。群里话题翻得快，
       回五分钟前的闲扯只会让人莫名其妙；更早的消息不是丢掉，而是作为
       上下文/``supersede`` 留痕。
    3. **全部过期就不开口**。``ALL_STALE`` 同样逐条留痕——"决定不接"与
       "没看见"必须在审计里能分开。

    ``include_ids`` 是同一个发言人在目标之后**连续**补充的那几条（与被并进
    批次的语义一致），上限 ``max_batch``；超出部分落进 ``supersede_ids``。
    """
    if max_batch < 1:
        raise InvalidValueError("max_batch 必须为正", value=max_batch)
    if directed_window < timedelta(0) or ambient_window < timedelta(0):
        raise InvalidValueError("窗口不能为负")

    ordered = tuple(sorted(candidates, key=_order_key))
    if not ordered:
        return TurnPlan(reason=TurnPlanReason.EMPTY)

    def fresh(item: TurnCandidate, window: timedelta) -> bool:
        return timedelta(0) <= at - item.occurred_at <= window

    directed = [item for item in ordered if item.directed and fresh(item, directed_window)]
    if directed:
        target = directed[0]
        reason = TurnPlanReason.DIRECTED
    else:
        newest = ordered[-1]
        if not fresh(newest, ambient_window):
            return TurnPlan(
                reason=TurnPlanReason.ALL_STALE,
                supersede_ids=tuple(item.message_id for item in ordered),
                details={"newest_age_seconds": f"{(at - newest.occurred_at).total_seconds():.0f}"},
            )
        target = newest
        reason = TurnPlanReason.LATEST

    # 目标之后同一发言人的连续补充并进同一批（与 W5 的合并边界一致）。
    index = ordered.index(target)
    burst = [target]
    for item in ordered[index + 1 :]:
        if item.sender_id != target.sender_id:
            break
        burst.append(item)

    kept = tuple(item.message_id for item in burst[:max_batch])
    kept_set = set(kept)
    superseded = tuple(item.message_id for item in ordered if item.message_id not in kept_set)
    return TurnPlan(
        reason=reason,
        target_message_id=target.message_id,
        include_ids=kept,
        supersede_ids=superseded,
        details={
            "target_age_seconds": f"{(at - target.occurred_at).total_seconds():.0f}",
            "candidates": str(len(ordered)),
        },
    )
