"""静默时段（安静时间）。

只表达"某个整点区间内不宜主动发言"，不处理时区换算——
调用方传入的 ``now`` 应当是已换算到目标时区的 aware datetime。
"""

from __future__ import annotations

from dataclasses import dataclass

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError


@dataclass(frozen=True, kw_only=True)
class QuietHours(ValueObject):
    """左闭右开区间；跨零点用 start > end 表示（如 22 -> 8）。"""

    start_hour: int
    end_hour: int

    def __post_init__(self) -> None:
        for value in (self.start_hour, self.end_hour):
            if not 0 <= value <= 23:
                raise InvalidValueError("小时必须在 0~23 之间", hour=value)

    def contains(self, hour: int) -> bool:
        if self.start_hour == self.end_hour:
            return False
        if self.start_hour < self.end_hour:
            return self.start_hour <= hour < self.end_hour
        return hour >= self.start_hour or hour < self.end_hour
