"""自治预算（Autonomy Budget）。

用途：约束 Agent 的发言频率与主动性，避免"越聊越来劲"。
设计要点：

* 能量用**整数**表示，避免浮点累积误差影响重放一致性；
* 回血按**整分钟**结算，残余秒数保留在 ``last_refill_at`` 中，因此
  "同一时间序列回放得到同一状态"成立；
* 时间只进不退：``now`` 早于上次结算时间时不做任何回血。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InsufficientBudgetError, InvalidValueError


@dataclass(frozen=True, kw_only=True)
class AutonomyRules(ValueObject):
    """预算参数。由配置注入，不允许在运行期自行修改。"""

    max_energy: int = 100
    regen_per_minute: int = 1
    busy_threshold: int = 20

    def __post_init__(self) -> None:
        if self.max_energy <= 0:
            raise InvalidValueError("max_energy 必须为正", max_energy=self.max_energy)
        if self.regen_per_minute < 0:
            raise InvalidValueError("regen_per_minute 不能为负")
        if not 0 <= self.busy_threshold <= self.max_energy:
            raise InvalidValueError(
                "busy_threshold 必须落在 [0, max_energy]",
                busy_threshold=self.busy_threshold,
            )


@dataclass(frozen=True, kw_only=True)
class AutonomyBudget(ValueObject):
    energy: int
    last_refill_at: datetime
    rules: AutonomyRules = AutonomyRules()

    def __post_init__(self) -> None:
        if self.energy < 0:
            raise InvalidValueError("energy 不能为负", energy=self.energy)
        if self.energy > self.rules.max_energy:
            raise InvalidValueError(
                "energy 超出上限", energy=self.energy, limit=self.rules.max_energy
            )

    @classmethod
    def full(cls, now: datetime, rules: AutonomyRules | None = None) -> AutonomyBudget:
        effective = rules or AutonomyRules()
        return cls(energy=effective.max_energy, last_refill_at=now, rules=effective)

    # ------------------------------------------------------------------ 行为
    def refill(self, now: datetime) -> AutonomyBudget:
        """按整分钟回血。时间倒退时原样返回。"""
        if now <= self.last_refill_at:
            return self

        elapsed_minutes = int((now - self.last_refill_at).total_seconds() // 60)
        if elapsed_minutes <= 0:
            return self

        gained = elapsed_minutes * self.rules.regen_per_minute
        return AutonomyBudget(
            energy=min(self.rules.max_energy, self.energy + gained),
            last_refill_at=self.last_refill_at + timedelta(minutes=elapsed_minutes),
            rules=self.rules,
        )

    def can_afford(self, cost: int) -> bool:
        if cost < 0:
            raise InvalidValueError("cost 不能为负", cost=cost)
        return self.energy >= cost

    def spend(self, cost: int, *, now: datetime) -> AutonomyBudget:
        """先回血再扣减。不足则拒绝（调用方应先用 ``can_afford`` 判断）。"""
        refilled = self.refill(now)
        if not refilled.can_afford(cost):
            raise InsufficientBudgetError(
                "能量不足，无法执行该行为",
                energy=refilled.energy,
                cost=cost,
            )
        return AutonomyBudget(
            energy=refilled.energy - cost,
            last_refill_at=refilled.last_refill_at,
            rules=refilled.rules,
        )

    @property
    def is_busy(self) -> bool:
        """忙碌：能量低于阈值，应减少主动行为。"""
        return self.energy < self.rules.busy_threshold

    def to_dict(self) -> dict[str, object]:
        return {
            "energy": self.energy,
            "last_refill_at": self.last_refill_at.isoformat(),
            "rules": {
                "max_energy": self.rules.max_energy,
                "regen_per_minute": self.rules.regen_per_minute,
                "busy_threshold": self.rules.busy_threshold,
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> AutonomyBudget:
        raw_rules = data.get("rules")
        rules = (
            AutonomyRules()
            if not isinstance(raw_rules, dict)
            else AutonomyRules(
                max_energy=int(raw_rules.get("max_energy", 100)),
                regen_per_minute=int(raw_rules.get("regen_per_minute", 1)),
                busy_threshold=int(raw_rules.get("busy_threshold", 20)),
            )
        )
        return cls(
            energy=int(data["energy"]),  # type: ignore[call-overload]
            last_refill_at=datetime.fromisoformat(str(data["last_refill_at"])),
            rules=rules,
        )
