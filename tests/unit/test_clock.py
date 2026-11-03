from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.application.nudge import _day_start
from nexus.shared.application.clock import BEIJING, Clock
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.domain.time import local_day_start, local_time
from nexus.shared.infra.clock import SystemClock


def test_returns_beijing_aware_datetime() -> None:
    now = SystemClock().now()

    assert now.tzinfo == BEIJING
    assert now.utcoffset() == timedelta(hours=8)


def test_satisfies_clock_protocol() -> None:
    assert isinstance(SystemClock(), Clock)


@pytest.mark.parametrize("offset", [0.0, 8.0, 5.5, -3.5])
def test_fixed_offset_preserves_instant_and_local_calendar_day(offset: float) -> None:
    utc = datetime.fromisoformat("2026-11-01T16:02:00+00:00")
    local = local_time(utc, utc_offset_hours=offset)
    assert local == utc
    assert local.utcoffset() == timedelta(hours=offset)
    assert local_time(local, utc_offset_hours=offset) == local
    assert local_day_start(local, utc_offset_hours=offset) == local_day_start(
        utc, utc_offset_hours=offset
    )


@pytest.mark.parametrize(
    "text",
    [
        "2026-11-01T16:02:00+00:00",
        "2026-11-02T00:02:00+08:00",
        "2026-11-01T12:32:00-03:30",
    ],
)
def test_nudge_day_starts_at_beijing_midnight_not_previous_afternoon(text: str) -> None:
    moment = datetime.fromisoformat(text)
    assert _day_start(moment, 8.0) == datetime.fromisoformat("2026-11-01T16:00:00+00:00")


def test_naive_time_is_rejected_without_host_timezone_fallback() -> None:
    with pytest.raises(InvalidValueError):
        local_time(datetime(2026, 11, 2), utc_offset_hours=8)


@pytest.mark.parametrize("offset", [24.0, -24.0, float("inf"), float("nan")])
def test_invalid_offset_is_a_domain_error(offset: float) -> None:
    with pytest.raises(InvalidValueError):
        local_time(datetime(2026, 11, 2, tzinfo=UTC), utc_offset_hours=offset)
