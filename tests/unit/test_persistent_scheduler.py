from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.application.ports import PendingMessage
from nexus.modules.conversation.application.task_scheduler import (
    ClaimSource,
    PersistentTaskScheduler,
    ScheduledWorker,
    TaskExecution,
)
from nexus.modules.conversation.domain.tasks import (
    TaskLease,
    TaskLeaseLostError,
    TaskSpec,
    TaskState,
)
from nexus.shared.domain.errors import DomainError

NOW = datetime(2026, 11, 3, tzinfo=UTC)


class Clock:
    def now(self) -> datetime:
        return NOW


def lease(number: int = 0, *, pool: str = "chat") -> TaskLease:
    return TaskLease(
        task=TaskSpec(
            task_id=f"task{number}",
            tenant_id="t",
            conversation_id=f"c{number}",
            source_message_id=f"m{number}",
            task_kind="reply" if pool == "chat" else "observe_message",
            occurred_at=NOW,
            available_at=NOW,
            deadline_at=NOW + timedelta(hours=1),
            pool=pool,
            input_version=1 if pool == "enhancement" else 0,
        ),
        token=f"token{number}",
        attempt=1,
        lease_until=NOW + timedelta(seconds=90),
    )


class Queue:
    def __init__(self, count: int = 1) -> None:
        self.pending = [lease(number) for number in range(count)]
        self.retries: list[tuple[str, bool]] = []
        self.retry_after: list[timedelta] = []
        self.finished: list[str] = []
        self.renew_lost = False
        self.renew_count = 0
        self.renewed = asyncio.Event()
        self.recovery_calls: list[datetime] = []
        self.recoverable = 0

    async def claim(
        self,
        *,
        now: datetime,
        pool: str = "chat",
        lease_duration: timedelta = timedelta(seconds=90),
    ) -> TaskLease | None:
        match = next(
            (item for item in self.pending if item.task.pool == pool),
            None,
        )
        if match is not None:
            self.pending.remove(match)
        return match

    async def renew(
        self,
        lease: TaskLease,
        *,
        now: datetime,
        duration: timedelta,
    ) -> TaskLease:
        if self.renew_lost:
            raise TaskLeaseLostError()
        self.renew_count += 1
        self.renewed.set()
        return lease

    async def retry(
        self,
        lease: TaskLease,
        *,
        now: datetime,
        error_code: str,
        retryable: bool,
        retry_after: timedelta = timedelta(),
        jitter: float = 0,
    ) -> TaskState:
        self.retries.append((error_code, retryable))
        self.retry_after.append(retry_after)
        return TaskState.RETRY_WAIT

    async def finish(
        self,
        lease: TaskLease,
        *,
        now: datetime,
        reason: str = "completed",
    ) -> None:
        self.finished.append(lease.task.task_id)

    async def retry_failed_enhancement(self, task_id: str, *, now: datetime) -> bool:
        return False

    async def recover_blocked_enhancement(self, *, now: datetime, limit: int = 3) -> int:
        self.recovery_calls.append(now)
        return self.recoverable


class Source:
    def __init__(self) -> None:
        self.started = False
        self.finished = False

    async def find_pending(
        self,
        *,
        since: datetime,
        exclude_sender: str | None,
        limit: int,
    ) -> Sequence[PendingMessage]:
        return ()

    async def find_open_threads(
        self,
        *,
        since: datetime,
        limit: int,
    ) -> Sequence[PendingMessage]:
        return ()

    async def reserve(self, message_ids: tuple[str, ...]) -> tuple[TaskLease, ...]:
        return (lease(),)

    async def begin_observation(self) -> None:
        self.started = True

    async def end_observation(self) -> None:
        self.finished = True


class Worker:
    def __init__(
        self,
        execution: TaskExecution,
        *,
        decided: bool = True,
        observation_failed: bool = False,
        crash: bool = False,
    ) -> None:
        self.execution = execution
        self.decided = decided
        self.observation_failed = observation_failed
        self.crash = crash

    async def run_once(self) -> object:
        if self.crash:
            raise RuntimeError("synthetic crash")
        self.execution.decided = self.decided
        self.execution.observation_failed = self.observation_failed
        if not self.decided:
            self.execution.error = DomainError(retryable=True)
        return None


async def test_success_releases_inline_observation_barrier() -> None:
    queue, source = Queue(), Source()
    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: source,
        lambda _, execution: Worker(execution),
    )
    assert await scheduler.run_once()
    assert source.started and source.finished
    assert not queue.retries
    assert not await scheduler.run_once()


async def test_tick_recovers_failed_enhancement_before_claiming() -> None:
    """一次瞬时失败不能把整个会话冻住：每一拍先尝试恢复被阻塞的观察任务。

    2026-11-23 实测：西安桌游群一条 observe_turn 失败后，该群 92 条消息堆在
    pending，18:38 之后一条都没决策。
    """
    queue, source = Queue(), Source()
    queue.recoverable = 1
    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: source,
        lambda _, execution: Worker(execution),
        recovery_interval_seconds=0.001,
    )

    assert await scheduler.run_once()

    assert queue.recovery_calls == [NOW]


async def test_recovery_failure_does_not_break_the_tick() -> None:
    class BrokenQueue(Queue):
        async def recover_blocked_enhancement(self, *, now: datetime, limit: int = 3) -> int:
            raise RuntimeError("db down")

    queue, source = BrokenQueue(), Source()
    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: source,
        lambda _, execution: Worker(execution),
        recovery_interval_seconds=0.001,
    )

    assert await scheduler.run_once()
    assert source.started and source.finished


async def test_enhancement_pool_finishes_only_after_observer_returns() -> None:
    queue, source = Queue(0), Source()
    queue.pending.append(lease(pool="enhancement"))
    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: source,
        lambda _, execution: Worker(execution),
    )
    assert await scheduler.run_once()
    assert queue.finished == ["task0"]
    assert not queue.retries


async def test_retry_uses_domain_retryability_and_does_not_finish_task() -> None:
    queue, source = Queue(), Source()
    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: source,
        lambda _, execution: Worker(execution, decided=False),
    )
    assert await scheduler.run_once()
    assert queue.retries == [("domain_error", True)]
    assert source.finished


async def test_enhancement_retry_waits_minutes_not_seconds() -> None:
    """观察任务失败后按**分钟级**退避重试。

    2026-11-24 实测：一次约 20 分钟的模型抖动里，104 条 observe 任务按
    2s/4s/8s 的指数退避三次全废，那段时间"谁是谁"一个都没记住。
    观察失败没有任何用户可见的替代品（回复还能重来，记忆不能），
    所以它的退避必须能跨过短时故障。
    """
    queue = Queue()
    queue.pending = [lease(0, pool="enhancement")]
    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: Source(),
        lambda _, execution: Worker(execution, decided=False),
    )

    assert await scheduler.run_once()

    assert queue.retry_after == [timedelta(minutes=10)]


async def test_chat_retry_keeps_fast_backoff() -> None:
    """回复任务仍用秒级退避：有人在等这条回复，慢一分钟观感完全不同。"""
    queue = Queue()
    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: Source(),
        lambda _, execution: Worker(execution, decided=False),
    )

    assert await scheduler.run_once()

    assert queue.retry_after == [timedelta()]


async def test_stuck_turn_is_cancelled_at_budget_and_retried() -> None:
    """模型挂住时不能无限占着 lane。

    2026-11-24 实测：provider 内部重试 + 退避让一次生成占住会话几十秒，同会话
    后面的消息全在排队，决策延迟峰值 24 分钟、17:00 一次排空 250 条。
    回复进 outbox 之前取消是安全的（UoW 回滚），所以到点就该放手重排。
    """
    queue, source = Queue(), Source()
    cancelled = asyncio.Event()

    class StuckWorker:
        async def run_once(self) -> object:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            return None

    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: source,
        lambda _, execution: StuckWorker(),
        heartbeat_seconds=0.01,
        turn_budget_seconds=0.05,
    )

    assert await asyncio.wait_for(scheduler.run_once(), timeout=2)

    assert cancelled.is_set()
    assert queue.retries == [("turn_budget_exceeded", True)]
    assert source.finished


async def test_budget_timeout_of_observation_keeps_minute_backoff() -> None:
    """超时砍断的观测任务也要按分钟级重排，不能跟着回复用秒级退避。"""
    queue = Queue()
    queue.pending = [lease(0, pool="enhancement")]

    class StuckWorker:
        async def run_once(self) -> object:
            await asyncio.Event().wait()
            return None

    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: Source(),
        lambda _, execution: StuckWorker(),
        heartbeat_seconds=0.01,
        turn_budget_seconds=0.05,
    )

    assert await asyncio.wait_for(scheduler.run_once(), timeout=2)

    assert queue.retries == [("turn_budget_exceeded", True)]
    assert queue.retry_after == [timedelta(minutes=10)]


async def test_observer_failure_stays_fail_closed() -> None:
    source = Source()
    scheduler = PersistentTaskScheduler(
        Queue(),
        Clock(),
        lambda _: source,
        lambda _, execution: Worker(execution, observation_failed=True),
    )
    assert await scheduler.run_once()
    assert source.started and not source.finished


async def test_predecision_crash_retries_and_releases_observation_barrier() -> None:
    queue, source = Queue(), Source()
    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: source,
        lambda _, execution: Worker(execution, crash=True),
    )
    assert await scheduler.run_once()
    assert source.started and source.finished
    assert queue.retries == [("task_execution_failed", True)]


async def test_postdecision_crash_preserves_observation_barrier() -> None:
    queue, source = Queue(), Source()
    execution: TaskExecution | None = None

    class PostdecisionCrash:
        async def run_once(self) -> object:
            assert execution is not None
            execution.decided = True
            raise RuntimeError("synthetic postdecision crash")

    def worker(_: ClaimSource, current: TaskExecution) -> PostdecisionCrash:
        nonlocal execution
        execution = current
        return PostdecisionCrash()

    scheduler = PersistentTaskScheduler(queue, Clock(), lambda _: source, worker)
    assert await scheduler.run_once()
    assert source.started and not source.finished
    assert not queue.retries


async def test_heartbeat_loss_cancels_worker_and_preserves_barrier() -> None:
    queue, source = Queue(), Source()
    queue.renew_lost = True
    cancelled = asyncio.Event()

    class WaitingWorker:
        async def run_once(self) -> object:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            return None

    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: source,
        lambda _, execution: WaitingWorker(),
        heartbeat_seconds=0.01,
    )
    assert await asyncio.wait_for(scheduler.run_once(), timeout=1)
    assert cancelled.is_set()
    assert not source.finished


async def test_heartbeat_renews_a_long_running_worker() -> None:
    queue, source = Queue(), Source()

    def worker_factory(
        _source: ClaimSource,
        execution: TaskExecution,
    ) -> ScheduledWorker:
        class WaitingWorker:
            async def run_once(self) -> object:
                await queue.renewed.wait()
                execution.decided = True
                return None

        return WaitingWorker()

    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: source,
        worker_factory,
        heartbeat_seconds=0.01,
    )
    assert await scheduler.run_once()
    assert queue.renew_count == 1
    assert source.finished
    assert not queue.retries


@pytest.mark.parametrize(
    ("lease_duration", "heartbeat_seconds"),
    [
        (timedelta(), 1),
        (timedelta(seconds=1), 1),
        (timedelta(seconds=1), 2),
    ],
)
async def test_scheduler_rejects_unsafe_heartbeat_configuration(
    lease_duration: timedelta,
    heartbeat_seconds: float,
) -> None:
    with pytest.raises(ValueError):
        PersistentTaskScheduler(
            Queue(),
            Clock(),
            lambda _: Source(),
            lambda _, execution: Worker(execution),
            lease_duration=lease_duration,
            heartbeat_seconds=heartbeat_seconds,
        )


async def test_scheduler_wakes_when_a_worker_frees_capacity() -> None:
    queue, stop = Queue(2), asyncio.Event()
    second_started = asyncio.Event()

    class ShortWorker:
        def __init__(self, execution: TaskExecution) -> None:
            self.execution = execution

        async def run_once(self) -> object:
            if self.execution.head.task.task_id == "task0":
                await asyncio.sleep(0.01)
            else:
                second_started.set()
            self.execution.decided = True
            return None

    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: Source(),
        lambda _, execution: ShortWorker(execution),
        concurrency=1,
        idle_seconds=10,
    )
    running = asyncio.create_task(scheduler.run_forever(stop=stop))
    try:
        await asyncio.wait_for(second_started.wait(), timeout=0.5)
    finally:
        stop.set()
        await asyncio.wait_for(running, timeout=1)


async def test_chat_slot_stays_available_during_background_backlog() -> None:
    queue, stop = Queue(0), asyncio.Event()
    queue.pending.extend(lease(number, pool="enhancement") for number in range(3))
    enhancement_started, chat_started = asyncio.Event(), asyncio.Event()

    class WaitingWorker:
        def __init__(self, execution: TaskExecution) -> None:
            self.execution = execution

        async def run_once(self) -> object:
            if self.execution.head.task.pool == "enhancement":
                enhancement_started.set()
                await asyncio.Future()
            else:
                self.execution.decided = True
                chat_started.set()
            return None

    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        lambda _: Source(),
        lambda _, execution: WaitingWorker(execution),
        concurrency=2,
        idle_seconds=0.01,
        reserve_chat_slot=True,
    )
    running = asyncio.create_task(scheduler.run_forever(stop=stop))
    try:
        await asyncio.wait_for(enhancement_started.wait(), timeout=1)
        queue.pending.append(lease(3))
        await asyncio.wait_for(chat_started.wait(), timeout=1)
        assert [item.task.task_id for item in queue.pending] == ["task1", "task2"]
    finally:
        stop.set()
        await asyncio.wait_for(running, timeout=1)


async def test_bounded_pool_and_shared_stop_cancel_and_await_all_children() -> None:
    queue, stop = Queue(10), asyncio.Event()
    active, peak = 0, 0
    started = asyncio.Event()
    sources: list[Source] = []

    def source_factory(_: TaskLease) -> Source:
        source = Source()
        sources.append(source)
        return source

    class WaitingWorker:
        async def run_once(self) -> object:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 2:
                started.set()
            try:
                await stop.wait()
                await asyncio.sleep(10)
            finally:
                active -= 1
            return None

    def worker(_: ClaimSource, execution: TaskExecution) -> WaitingWorker:
        return WaitingWorker()

    scheduler = PersistentTaskScheduler(
        queue,
        Clock(),
        source_factory,
        worker,
        concurrency=2,
        idle_seconds=0.01,
    )
    running = asyncio.create_task(scheduler.run_forever(stop=stop))
    await asyncio.wait_for(started.wait(), timeout=1)
    stop.set()
    await asyncio.wait_for(running, timeout=1)
    assert peak == 2 and active == 0
    assert len(queue.pending) == 8
    assert all(source.started and not source.finished for source in sources)
