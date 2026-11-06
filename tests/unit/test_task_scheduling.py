from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.domain.tasks import TaskSpec, retry_at
from nexus.shared.domain.errors import InvalidValueError

NOW = datetime(2026, 11, 3, tzinfo=UTC)


def spec(**kwargs: object) -> TaskSpec:
    values: dict[str, object] = {
        "task_id": "task",
        "tenant_id": "tenant",
        "conversation_id": "conversation",
        "source_message_id": "message",
        "task_kind": "reply",
        "occurred_at": NOW,
        "available_at": NOW,
        "deadline_at": NOW + timedelta(hours=1),
    }
    values.update(kwargs)
    return TaskSpec(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "values",
    [
        {"max_attempts": 0},
        {"pool": "unknown"},
        {"input_version": -1},
        {"deadline_at": NOW},
        {"task_id": ""},
        {"occurred_at": NOW.replace(tzinfo=None)},
    ],
)
def test_invalid_task_spec(values: dict[str, object]) -> None:
    with pytest.raises(InvalidValueError):
        spec(**values)


def test_retry_delay_is_bounded_and_respects_provider() -> None:
    assert retry_at(now=NOW, attempt=100) == NOW + timedelta(seconds=300)
    assert retry_at(now=NOW, attempt=1, jitter=1) == NOW + timedelta(seconds=4)
    assert retry_at(
        now=NOW,
        attempt=2,
        retry_after=timedelta(minutes=10),
    ) == NOW + timedelta(minutes=10)


@pytest.mark.parametrize("attempt,jitter", [(0, 0), (1, -1), (1, 1.1)])
def test_invalid_retry_policy(attempt: int, jitter: float) -> None:
    with pytest.raises(InvalidValueError):
        retry_at(now=NOW, attempt=attempt, jitter=jitter)
