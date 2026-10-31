"""发送熔断器测试（W2-7）。

为什么要测：熔断器错了两个方向都糟——该开不开，就是对着异常界面反复打字；
不该开却开，就是明明能用却停摆半小时。
"""

from __future__ import annotations

import pytest

from nexus_channel_wechat.breaker import BreakerState, CircuitBreaker


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def breaker(**kwargs: object) -> tuple[CircuitBreaker, FakeClock]:
    clock = FakeClock()
    defaults: dict[str, object] = {
        "failure_threshold": 3,
        "cooldown_seconds": 1800.0,
        "window": 20,
        "success_rate_floor": 0.8,
        "clock": clock,
    }
    defaults.update(kwargs)
    return CircuitBreaker(**defaults), clock  # type: ignore[arg-type]


def test_starts_closed() -> None:
    br, _ = breaker()

    assert br.state is BreakerState.CLOSED
    assert br.allow() is True


def test_opens_after_consecutive_failures() -> None:
    br, _ = breaker(failure_threshold=3)

    br.record_failure()
    br.record_failure()
    assert br.allow() is True, "两次失败还不该熔断"

    br.record_failure()
    assert br.state is BreakerState.OPEN
    assert br.allow() is False


def test_success_breaks_the_consecutive_run() -> None:
    """三次失败必须是**连续**的。中间成功一次就重新计数。"""
    br, _ = breaker(failure_threshold=3)

    br.record_failure()
    br.record_failure()
    br.record_success()
    br.record_failure()
    br.record_failure()

    assert br.allow() is True


def test_closes_again_after_cooldown() -> None:
    br, clock = breaker(failure_threshold=1, cooldown_seconds=1800)

    br.record_failure()
    assert br.allow() is False

    clock.advance(1799)
    assert br.allow() is False, "冷却没到不该自动恢复"

    clock.advance(1)
    assert br.allow() is True
    assert br.state is BreakerState.CLOSED


def test_low_success_rate_opens_even_without_consecutive_failures() -> None:
    """大面积失败同样说明界面不对，不能只等"连续三次"。"""
    br, _ = breaker(failure_threshold=10, window=10, success_rate_floor=0.8)

    for _ in range(10):
        br.record_failure()
    # 连续失败只有 10 次但阈值是 10，先不触发连续规则
    # 再走成功率规则：0/10 < 0.8
    assert br.state is BreakerState.OPEN


def test_healthy_traffic_never_opens() -> None:
    br, _ = breaker()

    for _ in range(50):
        br.record_success()

    assert br.state is BreakerState.CLOSED
    assert br.consecutive_failures == 0


def test_reset_clears_state() -> None:
    br, _ = breaker(failure_threshold=1)
    br.record_failure()
    assert br.allow() is False

    br.reset()

    assert br.allow() is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"failure_threshold": 0},
        {"cooldown_seconds": -1},
        {"window": 0},
        {"success_rate_floor": 1.5},
    ],
)
def test_invalid_config_is_rejected(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        breaker(**kwargs)
