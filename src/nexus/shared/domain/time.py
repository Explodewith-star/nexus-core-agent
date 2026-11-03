"""Pure fixed-offset conversions; never consult the host clock or timezone database."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from nexus.shared.domain.errors import InvalidValueError


def local_time(moment: datetime, *, utc_offset_hours: float) -> datetime:
    if moment.utcoffset() is None:
        raise InvalidValueError("时间必须带时区，不能依赖宿主机时区推断")
    try:
        target = timezone(timedelta(hours=utc_offset_hours))
    except (ValueError, OverflowError) as exc:
        raise InvalidValueError("时区偏移必须在负24至正24小时之间") from exc
    return moment.astimezone(target)


def local_day_start(moment: datetime, *, utc_offset_hours: float) -> datetime:
    return local_time(moment, utc_offset_hours=utc_offset_hours).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
