from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from nexus.shared.domain.base import AggregateRoot, Entity
from nexus.shared.domain.errors import InvalidValueError, ScopeMismatchError
from nexus.shared.domain.events import DomainEvent, jsonable

FIXED = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)


class _Person(Entity[str]):
    def __init__(self, id: str, name: str) -> None:
        super().__init__(id)
        self.name = name


class _Counter(AggregateRoot[str]):
    def bump(self) -> None:
        self.record_event(_Happened(occurred_at=FIXED, at=FIXED, tags=("a", "b")))


@dataclass(frozen=True, kw_only=True)
class _Happened(DomainEvent):
    at: datetime
    tags: tuple[str, ...] = ()


def test_entity_equality_uses_type_and_id() -> None:
    assert _Person("p1", "A") == _Person("p1", "B")
    assert _Person("p1", "A") != _Person("p2", "A")
    assert _Person("p1", "A") != "p1"


def test_entity_is_hashable_by_id() -> None:
    assert len({_Person("p1", "A"), _Person("p1", "B"), _Person("p2", "A")}) == 2


def test_aggregate_collects_and_drains_events() -> None:
    counter = _Counter("c1")
    counter.bump()
    counter.bump()

    assert counter.pending_event_count == 2
    assert counter.version == 0

    drained = counter.pull_events()

    assert len(drained) == 2
    assert counter.pending_event_count == 0
    assert counter.pull_events() == []


def test_domain_event_payload_is_jsonable() -> None:
    payload = _Happened(occurred_at=FIXED, at=FIXED, tags=("a", "b")).to_payload()

    assert payload["occurred_at"] == FIXED.isoformat()
    assert payload["at"] == FIXED.isoformat()
    assert payload["tags"] == ["a", "b"]


def test_domain_event_name_is_class_name() -> None:
    assert _Happened(occurred_at=FIXED, at=FIXED).event_name == "_Happened"


def test_jsonable_handles_nested_structures() -> None:
    assert jsonable({"k": [FIXED, (1, 2)]}) == {"k": [FIXED.isoformat(), [1, 2]]}


def test_domain_error_carries_code_and_context() -> None:
    error = ScopeMismatchError("作用域不一致", expected="a", actual="b")

    assert error.code == "scope_mismatch"
    assert error.http_status == 409
    assert "expected='a'" in str(error)


def test_invalid_value_defaults() -> None:
    error = InvalidValueError()

    assert error.http_status == 400
    assert error.code == "invalid_value"
