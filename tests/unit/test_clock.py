from __future__ import annotations

from datetime import timedelta

from nexus.shared.application.clock import Clock
from nexus.shared.infra.clock import SystemClock


def test_returns_utc_aware_datetime() -> None:
    now = SystemClock().now()

    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)


def test_satisfies_clock_protocol() -> None:
    assert isinstance(SystemClock(), Clock)
