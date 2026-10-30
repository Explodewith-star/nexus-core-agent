"""SystemClock：Clock Port 的默认实现。"""

from __future__ import annotations

from datetime import UTC, datetime


class SystemClock:
    """基于系统时间，始终返回 UTC 且带时区。"""

    def now(self) -> datetime:
        return datetime.now(UTC)
