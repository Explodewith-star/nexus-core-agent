"""Bounded execution for chat decisions and durable post-decision enhancements."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from time import perf_counter
from typing import Protocol

import structlog

from nexus.modules.conversation.application.auto_reply import ResponseProducer
from nexus.modules.conversation.application.ports import PendingMessage, PendingMessageQuery
from nexus.modules.conversation.application.produce_response import (
    ProduceResponseCommand,
    ProduceResponseResult,
)
from nexus.modules.conversation.application.tasks import TaskQueue
from nexus.modules.conversation.domain.tasks import (
    ENHANCEMENT_RETRY_AFTER,
    TaskLease,
    TaskLeaseLostError,
)
from nexus.shared.application.clock import Clock
from nexus.shared.application.result import Err, Result
from nexus.shared.domain.errors import DomainError


class ScheduledWorker(Protocol):
    async def run_once(self) -> object: ...


class ClaimSource(PendingMessageQuery, Protocol):
    async def reserve(self, message_ids: tuple[str, ...]) -> tuple[TaskLease, ...]: ...

    async def begin_observation(self) -> None: ...

    async def end_observation(self) -> None: ...


@dataclass
class TaskExecution:
    source: ClaimSource
    head: TaskLease
    leases: tuple[TaskLease, ...] = ()
    error: DomainError | None = None
    decided: bool = False
    observation_failed: bool = False
    lease_lost: bool = False


class TaskBoundProducer:
    """Inject exact batch leases without modifying AutoReplyWorker's decisions."""

    def __init__(
        self,
        producer: ResponseProducer,
        execution: TaskExecution,
    ) -> None:
        self._producer = producer
        self._execution = execution

    async def _command(self, command: ProduceResponseCommand) -> ProduceResponseCommand:
        covered = {
            command.message.message_id,
            *command.merged_message_ids,
            *command.overflow_message_ids,
        }
        leases = await self._execution.source.reserve(tuple(covered))
        self._execution.leases = leases
        return replace(command, task_leases=leases)

    async def handle(
        self,
        command: ProduceResponseCommand,
    ) -> Result[ProduceResponseResult, DomainError]:
        try:
            result = await self._producer.handle(await self._command(command))
        except DomainError as error:
            self._execution.error = error
            return Err(error)
        if isinstance(result, Err):
            self._execution.error = result.error
        else:
            self._execution.decided = True
        return result

    async def abandon(self, command: ProduceResponseCommand, *, reason_code: str) -> None:
        # A nonretryable pipeline error is finalized by the same fenced handler.
        # Retryable errors must never be converted into a successful task.
        if self._execution.error is not None and self._execution.error.retryable:
            return
        bound = await self._command(command)
        await self._producer.abandon(bound, reason_code=reason_code)
        self._execution.decided = True


@dataclass
class EnhancementTaskWorker:
    source: ClaimSource
    execution: TaskExecution
    observe: Callable[[PendingMessage, bool], Awaitable[None]]

    async def run_once(self) -> None:
        task = self.execution.head.task
        pending = await self.source.find_pending(
            since=task.occurred_at,
            exclude_sender=None,
            limit=1,
        )
        if len(pending) != 1 or pending[0].message_id != task.source_message_id:
            raise RuntimeError("Enhancement source message is unavailable")
        await self.observe(
            pending[0],
            task.task_kind in ("observe_turn", "sync_observation"),
        )
        self.execution.decided = True


@dataclass
class PersistentTaskScheduler:
    queue: TaskQueue
    clock: Clock
    source_factory: Callable[[TaskLease], ClaimSource]
    worker_factory: Callable[[ClaimSource, TaskExecution], ScheduledWorker]
    concurrency: int = 2
    lease_duration: timedelta = timedelta(seconds=90)
    heartbeat_seconds: float = 20
    idle_seconds: float = 1
    recovery_interval_seconds: float = 30
    turn_budget_seconds: float = 60.0
    """单轮硬上限。超时按可重试失败处理并**释放 lane**。

    2026-11-24 实测：模型服务抖动时一次生成会占住这个会话几十秒（provider
    内部还重试 2 次 + 退避），同会话后面的消息全部排队，决策延迟峰值 **24 分钟**，
    17:00 那 250 条 `no_reply` 就是积压一次性排空。回复还没进 outbox 之前
    取消是安全的（UoW 回滚，不存在"发了一半"），所以到点就放手比死等好。
    """
    reserve_chat_slot: bool = False
    _active: dict[asyncio.Task[None], str] = field(default_factory=dict, init=False)
    _next_pool: str = field(default="chat", init=False)
    _next_recovery: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        if self.concurrency < 1:
            raise ValueError("Task concurrency must be positive")
        if self.lease_duration <= timedelta():
            raise ValueError("Task lease duration must be positive")
        if not 0 < self.heartbeat_seconds < self.lease_duration.total_seconds():
            raise ValueError("Task heartbeat must be positive and shorter than its lease")
        if not self.idle_seconds > 0:
            raise ValueError("Task scheduler idle interval must be positive")
        if self.recovery_interval_seconds <= 0:
            raise ValueError("Task recovery interval must be positive")

    async def _claim_next(self) -> TaskLease | None:
        preferred = self._next_pool
        for pool in (preferred, "enhancement" if preferred == "chat" else "chat"):
            if pool == "enhancement" and self.reserve_chat_slot and self.concurrency > 1:
                active_enhancements = sum(value == "enhancement" for value in self._active.values())
                if active_enhancements >= self.concurrency - 1:
                    continue
            lease = await self.queue.claim(
                now=self.clock.now(),
                pool=pool,
                lease_duration=self.lease_duration,
            )
            if lease is not None:
                self._next_pool = "enhancement" if pool == "chat" else "chat"
                return lease
        return None

    async def run_once(self) -> bool:
        await self._recover_blocked(now=self.clock.now())
        lease = await self._claim_next()
        if lease is None:
            return False
        await self._execute(lease)
        return True

    async def _retry_failed_attempt(self, execution: TaskExecution) -> bool:
        if execution.decided or execution.observation_failed or execution.lease_lost:
            return False
        for lease in execution.leases or (execution.head,):
            try:
                await self.queue.retry(
                    lease,
                    now=self.clock.now(),
                    error_code=(
                        execution.error.code
                        if execution.error is not None
                        else "task_execution_failed"
                    ),
                    retryable=(execution.error.retryable if execution.error is not None else True),
                )
            except TaskLeaseLostError:
                structlog.get_logger(__name__).warning(
                    "task.retry_fenced",
                    task_id=lease.task.task_id,
                    attempt=lease.attempt,
                )
                return False
            except Exception as error:
                if isinstance(error, DomainError):
                    execution.error = error
                structlog.get_logger(__name__).warning(
                    "task.retry_failed",
                    task_id=lease.task.task_id,
                    error_type=type(error).__name__,
                )
                return False
        return True

    async def _execute(self, lease: TaskLease) -> None:
        started_at = self.clock.now()
        started = perf_counter()
        task = lease.task
        queue_ms = max(0, round((started_at - task.available_at).total_seconds() * 1000))
        log = structlog.get_logger(__name__)
        track_latency = task.pool == "chat" and (task.priority > 0 or queue_ms >= 5000)
        if track_latency:
            log.info(
                "conversation.task_started",
                message_id=task.source_message_id,
                task_id=task.task_id,
                attempt=lease.attempt,
                eligible_at=task.available_at.isoformat(),
                started_at=started_at.isoformat(),
                queue_ms=queue_ms,
            )
        source = self.source_factory(lease)
        execution = TaskExecution(source, lease, (lease,))
        work: asyncio.Task[object] | None = None
        pulse: asyncio.Task[None] | None = None
        try:
            await source.begin_observation()
            work = asyncio.create_task(self.worker_factory(source, execution).run_once())

            async def heartbeat() -> None:
                while True:
                    await asyncio.sleep(self.heartbeat_seconds)
                    if execution.decided:
                        continue
                    for member in execution.leases:
                        try:
                            await self.queue.renew(
                                member,
                                now=self.clock.now(),
                                duration=self.lease_duration,
                            )
                        except TaskLeaseLostError:
                            if not execution.decided:
                                execution.lease_lost = True
                                raise

            pulse = asyncio.create_task(heartbeat())
            done, _ = await asyncio.wait(
                (work, pulse),
                timeout=self.turn_budget_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                # 到点还没跑完：取消并释放 lane（见 ``turn_budget_seconds``）。
                # 此时回复还没进 outbox，取消是安全的；下一轮重试即可。
                structlog.get_logger(__name__).warning(
                    "task.turn_budget_exceeded",
                    task_id=lease.task.task_id,
                    budget_seconds=self.turn_budget_seconds,
                )
                work.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await work
                pulse.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pulse
                # 退避口径必须与非超时路径一致：观察任务被超时砍断同样要按分钟级
                # 重排，否则供应商抖 20 分钟时它会在 2s/4s/8s 里把次数烧光。
                retry_after = (
                    ENHANCEMENT_RETRY_AFTER if lease.task.pool == "enhancement" else timedelta()
                )
                for member in execution.leases:
                    await self.queue.retry(
                        member,
                        now=self.clock.now(),
                        error_code="turn_budget_exceeded",
                        retryable=True,
                        retry_after=retry_after,
                    )
                if not execution.observation_failed:
                    await source.end_observation()
                return
            if pulse in done:
                await pulse
            await work
            if not execution.decided:
                error = execution.error
                for member in execution.leases:
                    await self.queue.retry(
                        member,
                        now=self.clock.now(),
                        error_code=error.code if error is not None else "task_deferred",
                        retryable=error.retryable if error is not None else True,
                        # 观察任务用"分钟级"退避：它和回复共享同一个模型供应商，
                        # 按秒级退避（2s/4s/8s）在 20 分钟的抖动里必然三次全废，
                        # 而观察失败等于那段时间的记忆永久丢失
                        # （2026-11-24 实测 104 条 observe 任务一次抖动全部耗尽）。
                        retry_after=(
                            ENHANCEMENT_RETRY_AFTER
                            if lease.task.pool == "enhancement"
                            else timedelta()
                        ),
                    )
            elif lease.task.pool == "enhancement":
                await self.queue.finish(lease, now=self.clock.now())
            # Only a successfully returned worker releases the observation barrier.
            # Crashes/unknown observer outcomes stay fail-closed for explicit repair.
            if not execution.observation_failed:
                await source.end_observation()
            else:
                structlog.get_logger(__name__).warning(
                    "task.observation_failed",
                    task_id=lease.task.task_id,
                    observation_barrier="pending",
                )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            structlog.get_logger(__name__).warning(
                "task.execution_failed",
                task_id=lease.task.task_id,
                error_type=type(error).__name__,
                observation_barrier="pending",
            )
            if await self._retry_failed_attempt(execution):
                try:
                    await source.end_observation()
                except Exception as close_error:
                    structlog.get_logger(__name__).warning(
                        "task.observation_close_failed",
                        task_id=lease.task.task_id,
                        error_type=type(close_error).__name__,
                        observation_barrier="pending",
                    )
        finally:
            children = tuple(child for child in (work, pulse) if child is not None)
            for child in children:
                child.cancel()
            for child in children:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await child
            if track_latency:
                log.info(
                    "conversation.task_finished",
                    message_id=task.source_message_id,
                    task_id=task.task_id,
                    attempt=lease.attempt,
                    elapsed_ms=round((perf_counter() - started) * 1000),
                    decided=execution.decided,
                    error_code=execution.error.code if execution.error is not None else None,
                    observation_failed=execution.observation_failed,
                )

    async def _recover_blocked(self, *, now: datetime) -> None:
        """定期把"失败过、还没自动恢复过"的观察任务重排一次。

        没有它，一次瞬时失败就会把这个会话永久冻住：领 chat 任务的 SQL 有一道
        fail-closed 屏障，而 ``failed`` 是终态。2026-11-23 实测代价是西安桌游群
        92 条消息堆在 pending、18:38 之后一条都没决策。

        恢复本身失败只 warning——它是自愈手段，不该变成新的故障点。
        """
        loop_now = asyncio.get_running_loop().time()
        if loop_now < self._next_recovery:
            return
        self._next_recovery = loop_now + self.recovery_interval_seconds
        try:
            recovered = await self.queue.recover_blocked_enhancement(now=now)
        except Exception:
            structlog.get_logger(__name__).warning("task.recovery_failed")
            return
        if recovered:
            structlog.get_logger(__name__).warning("task.auto_recovered", count=recovered)

    async def run_forever(self, *, stop: asyncio.Event) -> None:
        try:
            while not stop.is_set():
                for task in self._active:
                    if task.done() and not task.cancelled() and task.exception() is not None:
                        structlog.get_logger(__name__).warning("task.start_failed")
                self._active = {
                    task: pool for task, pool in self._active.items() if not task.done()
                }
                await self._recover_blocked(now=self.clock.now())
                if len(self._active) < self.concurrency:
                    lease = await self._claim_next()
                    if lease is not None:
                        self._active[asyncio.create_task(self._execute(lease))] = lease.task.pool
                        continue
                stop_waiter = asyncio.create_task(stop.wait())
                try:
                    await asyncio.wait(
                        (*self._active, stop_waiter),
                        timeout=self.idle_seconds,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    stop_waiter.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await stop_waiter
        finally:
            for task in self._active:
                task.cancel()
            await asyncio.gather(*self._active, return_exceptions=True)
            self._active.clear()
