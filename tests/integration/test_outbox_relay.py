"""P4-R6 集成验收：Outbox → Redis Streams 投递。

单元测试只能证明循环语义，这里证明**真的把事件推到了 Redis**，
以及失败时退避字段真的被推进——那才是"至少一次"的物理依据。

运行：

    uv run pytest -m integration tests/integration/test_outbox_relay.py
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory
from nexus.shared.infra.outbox import DEFAULT_STREAM, OutboxRelay, OutboxRow

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(get_settings().database_url)
    factory = create_session_factory(engine)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
async def redis_client() -> AsyncIterator[Redis]:
    # 与 build_container 保持一致：消费端拿到的是 str，不是 bytes
    client = Redis.from_url(get_settings().redis_url, decode_responses=True)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
async def clean(
    session_factory: async_sessionmaker[AsyncSession], redis_client: Redis
) -> AsyncIterator[None]:
    """清空 outbox 表与测试用 stream，避免用例间互相干扰。"""

    async def wipe() -> None:
        async with session_factory() as s:
            await s.execute(text("TRUNCATE outbox"))
            await s.commit()
        await redis_client.delete(DEFAULT_STREAM)

    await wipe()
    yield
    await wipe()


async def add_outbox(
    factory: async_sessionmaker[AsyncSession],
    *,
    event_type: str = "response.ready",
    payload: dict[str, Any] | None = None,
) -> int:
    async with factory() as s:
        row = OutboxRow(
            aggregate_type="conversation",
            aggregate_id="conv-r6",
            event_type=event_type,
            payload=payload if payload is not None else {"action": "reply", "text": "hi"},
        )
        s.add(row)
        await s.commit()
        return int(row.id)


def relay_for(factory: async_sessionmaker[AsyncSession], redis: Redis) -> OutboxRelay:
    return OutboxRelay(factory, redis)


async def stream_entries(redis: Redis) -> list[tuple[str, dict[str, str]]]:
    raw = await redis.xrange(DEFAULT_STREAM)
    entries: list[tuple[str, dict[str, str]]] = []
    for entry_id, fields in raw or []:
        entries.append((str(entry_id), {str(k): str(v) for k, v in (fields or {}).items()}))
    return entries


# ---------------------------------------------------- 多实例并发（TD-7）


async def test_concurrent_relays_do_not_double_publish(
    clean: None, session_factory: async_sessionmaker[AsyncSession], redis_client: Redis
) -> None:
    """两个 relay 同时跑，同一条事件只能被投递一次。

    此前 ``_claim_batch`` 是裸 ``SELECT``（无 ``FOR UPDATE SKIP LOCKED``），
    两个进程会读到同一批未投递行，于是同一条事件进 stream 两次——
    消费端幂等能挡住重复副作用，但链路上会看到重复投递。
    """
    for _ in range(10):
        await add_outbox(session_factory)

    a = relay_for(session_factory, redis_client)
    b = relay_for(session_factory, redis_client)
    results = await asyncio.gather(a.run_once(), b.run_once())

    assert sum(results) == 10, f"两个 relay 合计只能投递 10 条，实际 {results}"
    entries = await stream_entries(redis_client)
    assert len(entries) == 10

    async with session_factory() as s:
        unpublished = await s.scalar(text("SELECT count(*) FROM outbox WHERE published_at IS NULL"))
    assert unpublished == 0


# ------------------------------------------------------------------ 正向路径


async def test_pending_event_is_published_to_stream(
    clean: None, session_factory: async_sessionmaker[AsyncSession], redis_client: Redis
) -> None:
    await add_outbox(session_factory)

    published = await relay_for(session_factory, redis_client).run_once()

    assert published == 1
    entries = await stream_entries(redis_client)
    assert len(entries) == 1
    _, fields = entries[0]
    assert fields["type"] == "response.ready"
    assert json.loads(fields["payload"])["action"] == "reply"


async def test_published_row_is_marked_and_not_republished(
    clean: None, session_factory: async_sessionmaker[AsyncSession], redis_client: Redis
) -> None:
    await add_outbox(session_factory)
    relay = relay_for(session_factory, redis_client)

    assert await relay.run_once() == 1
    assert await relay.run_once() == 0, "已投递的行不能被再取一次"

    async with session_factory() as s:
        published_at = await s.scalar(text("SELECT published_at FROM outbox"))
    assert published_at is not None

    assert len(await stream_entries(redis_client)) == 1


async def test_batch_publishes_all_pending(
    clean: None, session_factory: async_sessionmaker[AsyncSession], redis_client: Redis
) -> None:
    for index in range(5):
        await add_outbox(session_factory, payload={"seq": index})

    published = await relay_for(session_factory, redis_client).run_once()

    assert published == 5
    assert len(await stream_entries(redis_client)) == 5


async def test_payload_round_trips_without_mojibake(
    clean: None, session_factory: async_sessionmaker[AsyncSession], redis_client: Redis
) -> None:
    """中文必须原样到达消费端，不能被转义成 \\uXXXX 或损坏。"""
    await add_outbox(session_factory, payload={"text": "先看 df -h 确认分区"})

    await relay_for(session_factory, redis_client).run_once()

    _, fields = (await stream_entries(redis_client))[0]
    assert json.loads(fields["payload"])["text"] == "先看 df -h 确认分区"


# ------------------------------------------------------------------ 失败路径


async def test_redis_failure_keeps_row_pending_and_backs_off(
    clean: None, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """Redis 不可用时不丢事件：行保持未投递，attempts 递增，next_attempt 推后。"""
    await add_outbox(session_factory)
    dead_redis = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.2)
    try:
        published = await relay_for(session_factory, dead_redis).run_once()
    finally:
        await dead_redis.aclose()

    assert published == 0
    async with session_factory() as s:
        row = (
            await s.execute(text("SELECT published_at, attempts, next_attempt_at FROM outbox"))
        ).one()
    assert row[0] is None, "投递失败不能标记为已发布"
    assert row[1] == 1
    assert row[2] > NOW, "必须退避，否则会立刻重试打爆 Redis"


async def test_failed_row_is_retried_on_next_run(
    clean: None, session_factory: async_sessionmaker[AsyncSession], redis_client: Redis
) -> None:
    """退避到期后应能重新投递成功。"""
    await add_outbox(session_factory)
    dead_redis = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.2)
    try:
        await relay_for(session_factory, dead_redis).run_once()
    finally:
        await dead_redis.aclose()

    # 把退避时间拨到过去，模拟"等够了"
    async with session_factory() as s:
        await s.execute(text("UPDATE outbox SET next_attempt_at = now() - interval '1 minute'"))
        await s.commit()

    published = await relay_for(session_factory, redis_client).run_once()

    assert published == 1
    assert len(await stream_entries(redis_client)) == 1
