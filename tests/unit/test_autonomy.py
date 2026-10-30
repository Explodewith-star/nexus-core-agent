from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.domain.autonomy import AutonomyBudget, AutonomyRules
from nexus.shared.domain.errors import InsufficientBudgetError, InvalidValueError

T0 = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)


def test_full_budget_starts_at_max() -> None:
    budget = AutonomyBudget.full(T0, AutonomyRules(max_energy=80, regen_per_minute=2))

    assert budget.energy == 80
    assert budget.last_refill_at == T0


def test_refill_by_whole_minutes_only() -> None:
    budget = AutonomyBudget(energy=10, last_refill_at=T0, rules=AutonomyRules(regen_per_minute=2))

    assert budget.refill(T0 + timedelta(seconds=59)) == budget

    refilled = budget.refill(T0 + timedelta(minutes=3, seconds=30))

    assert refilled.energy == 16
    assert refilled.last_refill_at == T0 + timedelta(minutes=3)


def test_refill_never_exceeds_max() -> None:
    budget = AutonomyBudget(energy=95, last_refill_at=T0, rules=AutonomyRules(max_energy=100))

    refilled = budget.refill(T0 + timedelta(hours=5))

    assert refilled.energy == 100


def test_refill_ignores_time_going_backwards() -> None:
    budget = AutonomyBudget(energy=50, last_refill_at=T0)

    assert budget.refill(T0 - timedelta(minutes=10)) == budget


def test_spend_refills_first() -> None:
    budget = AutonomyBudget(energy=5, last_refill_at=T0, rules=AutonomyRules(regen_per_minute=1))

    spent = budget.spend(8, now=T0 + timedelta(minutes=5))

    assert spent.energy == 2


def test_spend_rejects_when_insufficient() -> None:
    budget = AutonomyBudget(energy=3, last_refill_at=T0)

    assert budget.can_afford(4) is False
    with pytest.raises(InsufficientBudgetError):
        budget.spend(4, now=T0)


def test_is_busy_uses_threshold() -> None:
    rules = AutonomyRules(busy_threshold=20)

    assert AutonomyBudget(energy=19, last_refill_at=T0, rules=rules).is_busy is True
    assert AutonomyBudget(energy=20, last_refill_at=T0, rules=rules).is_busy is False


def test_negative_energy_is_invalid() -> None:
    with pytest.raises(InvalidValueError):
        AutonomyBudget(energy=-1, last_refill_at=T0)


def test_energy_above_max_is_invalid() -> None:
    with pytest.raises(InvalidValueError):
        AutonomyBudget(energy=101, last_refill_at=T0, rules=AutonomyRules(max_energy=100))


def test_budget_round_trips_through_dict() -> None:
    budget = AutonomyBudget(
        energy=42,
        last_refill_at=T0,
        rules=AutonomyRules(max_energy=90, regen_per_minute=3, busy_threshold=15),
    )

    assert AutonomyBudget.from_dict(budget.to_dict()) == budget
