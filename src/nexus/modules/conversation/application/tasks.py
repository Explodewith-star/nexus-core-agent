"""Task ports usable inside the receive/decision UnitOfWork."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Protocol

from nexus.modules.conversation.domain.tasks import TaskLease, TaskSpec, TaskState


class TaskRepository(Protocol):
    async def register(self, task: TaskSpec) -> bool: ...

    async def fence(self, lease: TaskLease, *, now: datetime) -> None: ...

    async def finish(
        self,
        lease: TaskLease,
        *,
        now: datetime,
        state: TaskState = TaskState.COMPLETED,
        reason: str = "completed",
    ) -> None: ...

    async def reserve_batch(
        self,
        lease: TaskLease,
        message_ids: tuple[str, ...],
        *,
        now: datetime,
    ) -> tuple[TaskLease, ...]: ...

    async def cancel(self, task_id: str, *, tenant_id: str, now: datetime) -> bool: ...


class TaskQueue(Protocol):
    async def claim(
        self,
        *,
        now: datetime,
        pool: str = "chat",
        lease_duration: timedelta = timedelta(seconds=90),
    ) -> TaskLease | None: ...

    async def renew(
        self,
        lease: TaskLease,
        *,
        now: datetime,
        duration: timedelta,
    ) -> TaskLease: ...

    async def finish(
        self,
        lease: TaskLease,
        *,
        now: datetime,
        reason: str = "completed",
    ) -> None: ...

    async def retry_failed_enhancement(self, task_id: str, *, now: datetime) -> bool: ...

    async def recover_blocked_enhancement(self, *, now: datetime, limit: int = 3) -> int: ...

    async def retry(
        self,
        lease: TaskLease,
        *,
        now: datetime,
        error_code: str,
        retryable: bool,
        retry_after: timedelta = timedelta(),
        jitter: float = 0,
    ) -> TaskState: ...
