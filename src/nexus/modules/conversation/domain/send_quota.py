"""发送配额（W2）。

**为什么需要它**：通道侧已有的护栏（rhythm / 打字时延 / 发前硬校验）解决的是
"单次像不像人"，解决不了"一天像不像人"。真人不会一小时回同一个人 5 次，
而程序会——这恰好是最典型的风控特征。

**为什么放在领域层**：判定必须是纯函数（``records + now -> decision``），
不读时钟、不查库。配额这种东西一旦掺进 IO，就没法用单测覆盖"刚好第 3 条"
和"跨小时重置"这类边界，而边界正是它全部的意义所在。

**窗口用滚动 24 小时 / 60 分钟，不用自然日**：自然日要处理时区，而"今天已经
发了 20 条"在凌晨 0 点重置的语义对风控毫无意义——对方看到的是一条时间轴。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError

#: 统计窗口。滚动窗口，与自然日无关。
HOUR = timedelta(hours=1)
DAY = timedelta(hours=24)


class SendKind(StrEnum):
    """这条消息是"对方找我"还是"我自己插话"。

    这个区分不是分类癖：两者被风控看待的严重程度差一个量级。
    被动回复是对方挑起的对话，主动发言是程序自己冒出来的。
    """

    PASSIVE = "passive"
    PROACTIVE = "proactive"


class QuotaReason(StrEnum):
    OK = "ok"
    HOURLY_LIMIT = "hourly_limit"
    DAILY_LIMIT = "daily_limit"
    PROACTIVE_DAILY_LIMIT = "proactive_daily_limit"
    PROACTIVE_TOO_SOON = "proactive_too_soon"


@dataclass(frozen=True, kw_only=True)
class SendRecord(ValueObject):
    """一条已经发出去（或已进入发送队列）的流水。"""

    conversation_id: str
    sent_at: datetime
    kind: SendKind = SendKind.PASSIVE
    chars: int = 0

    def __post_init__(self) -> None:
        if not self.conversation_id:
            raise InvalidValueError("conversation_id 不能为空")
        if self.chars < 0:
            raise InvalidValueError("chars 不能为负", value=self.chars)


@dataclass(frozen=True, kw_only=True)
class SendQuotaConfig(ValueObject):
    """配额数值。默认值来自"真人不会这么干"的经验下限，不是拍出来的美观数字。

    被动上限刻意留得比直觉宽：被 @ 了不回才是 bug，配额是用来兜住
    "回复风暴"（模型抽风、重试循环）的，不是用来压抑正常对话的。
    """

    passive_hourly: int = 3
    passive_daily: int = 20
    proactive_daily: int = 1
    proactive_min_gap_minutes: int = 120

    def __post_init__(self) -> None:
        for name in (
            "passive_hourly",
            "passive_daily",
            "proactive_daily",
            "proactive_min_gap_minutes",
        ):
            if getattr(self, name) < 0:
                raise InvalidValueError(f"{name} 不能为负", value=getattr(self, name))


@dataclass(frozen=True, kw_only=True)
class SendQuotaDecision:
    allowed: bool
    reason: QuotaReason
    used_hourly: int
    used_daily: int
    limit: int

    @property
    def ok(self) -> bool:
        return self.allowed


class SendQuotaPolicy:
    """无状态：同一 ``records + kind + now`` 永远得到同一结论。"""

    def __init__(self, config: SendQuotaConfig | None = None) -> None:
        self._config = config or SendQuotaConfig()

    @property
    def config(self) -> SendQuotaConfig:
        return self._config

    def decide(
        self,
        records: Sequence[SendRecord],
        *,
        kind: SendKind,
        now: datetime,
    ) -> SendQuotaDecision:
        """``records`` 必须是**同一个会话**的流水，由调用方保证。

        策略不认识会话：它只回答"照这些流水看，现在还能不能再发一条"。
        让它自己去过滤会话会把"查哪些流水"的业务判断塞进领域层，
        而查询范围（窗口多长、要不要连主动一起算）本来就是调用方的决定。
        """
        config = self._config
        in_hour = [r for r in records if r.sent_at > now - HOUR]
        in_day = [r for r in records if r.sent_at > now - DAY]

        if kind is SendKind.PASSIVE:
            if len(in_hour) >= config.passive_hourly:
                return self._deny(
                    QuotaReason.HOURLY_LIMIT,
                    used_hourly=len(in_hour),
                    used_daily=len(in_day),
                    limit=config.passive_hourly,
                )
            if len(in_day) >= config.passive_daily:
                return self._deny(
                    QuotaReason.DAILY_LIMIT,
                    used_hourly=len(in_hour),
                    used_daily=len(in_day),
                    limit=config.passive_daily,
                )
            return SendQuotaDecision(
                allowed=True,
                reason=QuotaReason.OK,
                used_hourly=len(in_hour),
                used_daily=len(in_day),
                limit=config.passive_daily,
            )

        proactive = [r for r in in_day if r.kind is SendKind.PROACTIVE]
        if len(proactive) >= config.proactive_daily:
            return self._deny(
                QuotaReason.PROACTIVE_DAILY_LIMIT,
                used_hourly=len(in_hour),
                used_daily=len(in_day),
                limit=config.proactive_daily,
            )
        if proactive:
            last = max(r.sent_at for r in proactive)
            gap = timedelta(minutes=config.proactive_min_gap_minutes)
            if now - last < gap:
                return self._deny(
                    QuotaReason.PROACTIVE_TOO_SOON,
                    used_hourly=len(in_hour),
                    used_daily=len(in_day),
                    limit=config.proactive_min_gap_minutes,
                )
        return SendQuotaDecision(
            allowed=True,
            reason=QuotaReason.OK,
            used_hourly=len(in_hour),
            used_daily=len(in_day),
            limit=config.proactive_daily,
        )

    @staticmethod
    def _deny(
        reason: QuotaReason, *, used_hourly: int, used_daily: int, limit: int
    ) -> SendQuotaDecision:
        return SendQuotaDecision(
            allowed=False,
            reason=reason,
            used_hourly=used_hourly,
            used_daily=used_daily,
            limit=limit,
        )
