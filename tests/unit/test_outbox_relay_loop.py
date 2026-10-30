"""OutboxRelay.run_forever 的循环语义。

这里不测投递本身（那是集成测试的事），只测**循环不会意外死掉**：
relay 一停，整个系统的回复就永久卡在 outbox 里，没有任何补救途径。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, cast

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.shared.infra.outbox import OutboxRelay


def bare_relay() -> OutboxRelay:
    """不连任何东西的 relay，只为测循环而存在。"""
    return OutboxRelay(
        cast(async_sessionmaker[AsyncSession], None),
        cast(Redis, None),
    )


def patch_once(relay: OutboxRelay, monkeypatch: pytest.MonkeyPatch, fn: Any) -> None:
    monkeypatch.setattr(relay, "run_once", fn)


async def test_stops_when_event_is_set(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    relay = bare_relay()
    calls: list[int] = []

    async def once() -> int:
        calls.append(1)
        return 0

    patch_once(relay, monkeypatch, once)
    stop = asyncio.Event()

    async def stopper() -> None:
        await asyncio.sleep(0.02)
        stop.set()

    await asyncio.gather(relay.run_forever(interval_seconds=0.005, stop=stop), stopper())

    assert len(calls) >= 1


async def test_batch_exception_does_not_terminate_loop(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Redis 抖一下不能让 relay 退出——否则回复永久卡死。"""
    relay = bare_relay()
    calls: list[int] = []
    stop = asyncio.Event()

    async def flaky() -> int:
        calls.append(1)
        if len(calls) >= 3:
            stop.set()
        raise RuntimeError("redis is down")

    patch_once(relay, monkeypatch, flaky)

    await relay.run_forever(interval_seconds=0.001, stop=stop)

    assert len(calls) >= 3, "抛异常后必须继续下一轮"


async def test_stop_wakes_up_without_waiting_full_interval(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """关闭时不该等满一个轮询周期，否则最后一次停机要好几百毫秒。"""
    relay = bare_relay()

    async def once() -> int:
        return 0

    patch_once(relay, monkeypatch, once)
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.02, stop.set)

    started = time.perf_counter()
    await relay.run_forever(interval_seconds=30, stop=stop)
    elapsed = time.perf_counter() - started

    assert elapsed < 5, f"应被 stop 立即唤醒，实际等了 {elapsed:.1f}s"


async def test_loop_keeps_calling_run_once(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    relay = bare_relay()
    calls: list[int] = []
    stop = asyncio.Event()

    async def counting() -> int:
        calls.append(1)
        if len(calls) >= 5:
            stop.set()
        return 1

    patch_once(relay, monkeypatch, counting)

    await relay.run_forever(interval_seconds=0.001, stop=stop)

    assert len(calls) == 5
