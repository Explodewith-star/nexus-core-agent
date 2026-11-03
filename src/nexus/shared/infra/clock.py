"""SystemClock：Clock Port 的默认实现。"""

from __future__ import annotations

from datetime import UTC, datetime

from nexus.shared.application.clock import BEIJING


class SystemClock:
    """基于系统时间返回北京时间；保留同一绝对时刻。"""

    def now(self) -> datetime:
        return datetime.now(UTC).astimezone(BEIJING)
