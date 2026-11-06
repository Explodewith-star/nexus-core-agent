"""Replayable scheduling values; clocks and random backoff are supplied by callers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from nexus.shared.domain.errors import DomainError, InvalidValueError


class TaskState(StrEnum):
    PENDING = "pending"
    LEASED = "leased"
    RETRY_WAIT = "retry_wait"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


TERMINAL_STATES = (
    TaskState.COMPLETED,
    TaskState.FAILED,
    TaskState.CANCELLED,
    TaskState.EXPIRED,
)


class TaskLeaseLostError(DomainError):
    """The task no longer belongs to this execution attempt."""

    code = "task_lease_lost"


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    tenant_id: str
    conversation_id: str
    source_message_id: str
    task_kind: str
    occurred_at: datetime
    available_at: datetime
    deadline_at: datetime
    channel_sequence: int | None = None
    pool: str = "chat"
    input_version: int = 0
    max_attempts: int = 3
    priority: int = 0

    def __post_init__(self) -> None:
        if self.pool not in ("chat", "enhancement"):
            raise InvalidValueError("Unknown task pool")
        if not all(
            (
                self.task_id,
                self.tenant_id,
                self.conversation_id,
                self.source_message_id,
                self.task_kind,
            )
        ):
            raise InvalidValueError("Task identity must not be empty")
        times = (self.occurred_at, self.available_at, self.deadline_at)
        if any(value.utcoffset() is None for value in times):
            raise InvalidValueError("Task timestamps must be timezone aware")
        if self.deadline_at <= self.available_at or self.max_attempts < 1:
            raise InvalidValueError("Invalid task deadline or retry bound")
        if self.input_version < 0:
            raise InvalidValueError("Input version must not be negative")


@dataclass(frozen=True)
class TaskLease:
    task: TaskSpec
    token: str
    attempt: int
    lease_until: datetime
    state: TaskState = TaskState.LEASED


def retry_at(
    *,
    now: datetime,
    attempt: int,
    retry_after: timedelta = timedelta(),
    jitter: float = 0.0,
) -> datetime:
    if attempt < 1 or not 0 <= jitter <= 1 or retry_after < timedelta():
        raise InvalidValueError("Invalid retry policy input")
    seconds = min(300, 2 ** min(attempt, 9)) * (1 + jitter)
    return now + max(timedelta(seconds=seconds), retry_after)
