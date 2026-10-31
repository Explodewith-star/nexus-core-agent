"""发送熔断器（W2-7）。

**为什么需要它**：通道现在只累加 ``sent/failed/skipped`` 计数，失败率突增
也不会自己停下来。而"连续发送失败还继续尝试"是最糟的机器行为——它在对着
一个明显不正常的界面反复打字，比停半小时危险得多。

规则（都可配）：
* 连续失败 ``failure_threshold`` 次 → 打开熔断，冷却 ``cooldown_seconds``；
* 近 ``window`` 次里成功率低于 ``success_rate_floor`` → 同样打开。

**状态只存在内存**，进程重启即清零。这是刻意的取舍：重启是人工动作，
人是在看到异常之后才重启的，此时清零比继承一个来路不明的"打开"更合理。
如果将来要多实例共享，再挪到 Redis。

**时钟注入**：用 ``time.monotonic`` 而不是 ``time.time``——墙上时钟会因为
校时回跳，而"冷却了多久"必须单调。
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"


@dataclass
class CircuitBreaker:
    """失败计数 + 冷却。线程安全由调用方保证（发送本身已有锁）。"""

    failure_threshold: int = 3
    cooldown_seconds: float = 1800.0
    window: int = 20
    success_rate_floor: float = 0.8
    clock: Callable[[], float] = time.monotonic
    _consecutive_failures: int = field(default=0, init=False)
    _outcomes: deque[bool] = field(default_factory=deque, init=False)
    _opened_at: float | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if self.failure_threshold <= 0:
            raise ValueError("failure_threshold 必须为正")
        if self.cooldown_seconds < 0:
            raise ValueError("cooldown_seconds 不能为负")
        if self.window <= 0:
            raise ValueError("window 必须为正")
        if not 0.0 <= self.success_rate_floor <= 1.0:
            raise ValueError("success_rate_floor 必须在 [0, 1]")
        self._outcomes = deque(maxlen=self.window)

    # ------------------------------------------------------------------ 查询
    @property
    def state(self) -> BreakerState:
        if self._opened_at is not None and not self._cooldown_elapsed():
            return BreakerState.OPEN
        return BreakerState.CLOSED

    def allow(self) -> bool:
        """现在能不能发。冷却结束后自动半开（放行，靠下一次结果决定去留）。"""
        if self._opened_at is not None and self._cooldown_elapsed():
            self._reset()
        return self.state is BreakerState.CLOSED

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    # ------------------------------------------------------------------ 反馈
    def record_success(self) -> None:
        self._consecutive_failures = 0
        self._outcomes.append(True)

    def record_failure(self) -> None:
        self._consecutive_failures += 1
        self._outcomes.append(False)
        if self._consecutive_failures >= self.failure_threshold:
            self._open()
            return
        # 连续失败没到线，但大面积失败同样说明界面不对
        successes = sum(1 for ok in self._outcomes if ok)
        if (
            len(self._outcomes) >= self.window
            and successes / len(self._outcomes) < self.success_rate_floor
        ):
            self._open()

    def reset(self) -> None:
        self._reset()

    # ------------------------------------------------------------------ 内部
    def _open(self) -> None:
        self._opened_at = self.clock()

    def _reset(self) -> None:
        self._opened_at = None
        self._consecutive_failures = 0
        self._outcomes.clear()

    def _cooldown_elapsed(self) -> bool:
        return (
            self._opened_at is not None
            and (self.clock() - self._opened_at) >= self.cooldown_seconds
        )
