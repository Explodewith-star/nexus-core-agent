"""时间来源 Port。

领域层与应用层禁止直接调用 datetime.now()，一律通过本 Protocol 注入，
以便在测试中冻结时间（例如验证频控窗口、冷却期、幂等窗口）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    """时钟抽象。"""

    def now(self) -> datetime:
        """返回带时区的当前时间（UTC）。"""
        ...
