"""P1 集成验收用例（需要真实 PostgreSQL）。

覆盖《第一阶段实施清单》2.6 的 8 条验收标准：

```text
1  F1 投递        → inbound_events 1 / messages 1 / outbox 1
2  F1 重复投递    → duplicate=true，三表行数不变
3  不同实例同 key  → 两条独立事件
4  少字段事件      → 契约校验拒绝，无写入
5  作用域不一致    → 409 语义，无写入
6  乱序事件        → 入库成功，last_sequence 不变
7  事务失败        → 整体回滚，outbox 无残留
8  5 个 fixture 回放 → 各会话 message_count 与预期一致
```

运行：

    uv run pytest -m integration tests/integration/test_receive_event.py
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.contracts.canonical_event import CanonicalEvent
from nexus.modules.conversation.application.ports import (
    InboundEventRecord,
    OutboxMessage,
)
from nexus.modules.conversation.application.receive_event import (
    ReceiveEventHandler,
    ReceiveEventResult,
)
from nexus.modules.conversation.domain.conversation import ReceiveOutcome
from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork
from nexus.modules.conversation.interface.mapping import to_command
from nexus.shared.application.result import Err, Ok
from nexus.shared.domain.errors import ScopeMismatchError
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures"
NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)


class FixedClock:
    def now(self) -> datetime:
        return NOW


@pytest.fixture
async def session_factory():  # type: ignore[no-untyped-def]
    engine = create_engine(get_settings().database_url)
    factory = create_session_factory(engine)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
async def clean_factory(session_factory: async_sessionmaker[AsyncSession]):  # type: ignore[no-untyped-def]
    """每个用例前清空业务表，保证互不干扰。"""
    async with session_factory() as s:
        await s.execute(text("TRUNCATE outbox, messages, inbound_events, conversations CASCADE"))
        await s.commit()
    yield session_factory


def handler_for(factory: async_sessionmaker[AsyncSession]) -> ReceiveEventHandler:
    return ReceiveEventHandler(
        uow_factory=lambda: SqlAlchemyUnitOfWork(factory),
        clock=FixedClock(),
    )


def load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def event_of(name: str) -> CanonicalEvent:
    return CanonicalEvent.model_validate(load_fixture(name))


async def counts(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
    async with factory() as s:
        return {
            "inbound_events": await s.scalar(text("SELECT count(*) FROM inbound_events")) or 0,
            "messages": await s.scalar(text("SELECT count(*) FROM messages")) or 0,
            "outbox": await s.scalar(text("SELECT count(*) FROM outbox")) or 0,
            "conversations": await s.scalar(text("SELECT count(*) FROM conversations")) or 0,
        }


async def last_sequence(
    factory: async_sessionmaker[AsyncSession], conversation_id: str
) -> int | None:
    async with factory() as s:
        value = await s.scalar(
            text("SELECT last_sequence FROM conversations WHERE conversation_id=:c"),
            {"c": conversation_id},
        )
        return None if value is None else int(value)


async def message_count(factory: async_sessionmaker[AsyncSession], conversation_id: str) -> int:
    async with factory() as s:
        value = await s.scalar(
            text("SELECT message_count FROM conversations WHERE conversation_id=:c"),
            {"c": conversation_id},
        )
        return int(value or 0)


# --------------------------------------------------------------------- 用例 1


async def test_first_event_writes_all_three_tables(clean_factory) -> None:  # type: ignore[no-untyped-def]
    result = await handler_for(clean_factory).handle(to_command(event_of("f1-group-mention.json")))

    assert isinstance(result, Ok)
    body: ReceiveEventResult = result.value
    assert body.duplicate is False
    assert body.outcome is ReceiveOutcome.ACCEPTED

    snapshot = await counts(clean_factory)
    assert snapshot["inbound_events"] == 1
    assert snapshot["messages"] == 1
    assert snapshot["outbox"] == 1
    assert snapshot["conversations"] == 1


# --------------------------------------------------------------------- 用例 2


async def test_duplicate_event_has_no_side_effects(clean_factory) -> None:  # type: ignore[no-untyped-def]
    handler = handler_for(clean_factory)
    command = to_command(event_of("f1-group-mention.json"))

    first = await handler.handle(command)
    before = await counts(clean_factory)
    second = await handler.handle(command)
    after = await counts(clean_factory)

    assert isinstance(first, Ok) and first.value.duplicate is False
    assert isinstance(second, Ok) and second.value.duplicate is True
    assert before == after


# --------------------------------------------------------------------- 用例 3


async def test_same_key_different_instance_are_independent(clean_factory) -> None:  # type: ignore[no-untyped-def]
    """幂等键在「渠道实例」维度内唯一，不是全局唯一。

    注意：不同实例必须对应不同会话——同一会话跨实例本身违反作用域不变量，
    会被 assert_scope 拒绝（这是正确行为，不是限制）。
    """
    handler = handler_for(clean_factory)
    payload = load_fixture("f1-group-mention.json")

    other = json.loads(json.dumps(payload))
    other["event_id"] = "evt-other-instance"
    other["channel"]["channel_instance_id"] = "wx-2"
    other["conversation"]["conversation_id"] = "c-group-2"

    first = await handler.handle(to_command(CanonicalEvent.model_validate(payload)))
    second = await handler.handle(to_command(CanonicalEvent.model_validate(other)))

    assert isinstance(first, Ok) and first.value.duplicate is False
    assert isinstance(second, Ok) and second.value.duplicate is False

    snapshot = await counts(clean_factory)
    assert snapshot["inbound_events"] == 2
    assert snapshot["conversations"] == 2


# --------------------------------------------------------------------- 用例 4


async def test_invalid_event_is_rejected_before_any_write(clean_factory) -> None:  # type: ignore[no-untyped-def]
    from pydantic import ValidationError

    payload = load_fixture("f1-group-mention.json")
    del payload["idempotency_key"]

    with pytest.raises(ValidationError):
        CanonicalEvent.model_validate(payload)

    snapshot = await counts(clean_factory)
    assert snapshot == {
        "inbound_events": 0,
        "messages": 0,
        "outbox": 0,
        "conversations": 0,
    }


# --------------------------------------------------------------------- 用例 5


async def test_scope_mismatch_leaves_no_partial_writes(clean_factory) -> None:  # type: ignore[no-untyped-def]
    handler = handler_for(clean_factory)
    await handler.handle(to_command(event_of("f1-group-mention.json")))
    before = await counts(clean_factory)

    payload = load_fixture("f1-group-mention.json")
    payload["event_id"] = "evt-scope-mismatch"
    payload["idempotency_key"] = "wx-1:c-group-1:9999"
    payload["channel"]["channel_instance_id"] = "wx-2"  # 与会话作用域不一致

    result = await handler.handle(to_command(CanonicalEvent.model_validate(payload)))

    assert isinstance(result, Err)
    assert isinstance(result.error, ScopeMismatchError)
    assert result.error.http_status == 409

    after = await counts(clean_factory)
    # inbound_events 会先插入并回滚，因此总行数不变
    assert after == before


# --------------------------------------------------------------------- 用例 6


async def test_out_of_order_event_is_stored_without_advancing_sequence(clean_factory) -> None:  # type: ignore[no-untyped-def]
    handler = handler_for(clean_factory)
    await handler.handle(to_command(event_of("f1-group-mention.json")))
    baseline = await last_sequence(clean_factory, "c-group-1")

    payload = load_fixture("f1-group-mention.json")
    payload["event_id"] = "evt-out-of-order"
    payload["idempotency_key"] = "wx-1:c-group-1:555555"
    payload["message"]["message_id"] = "m-ooo"
    payload["message"]["channel_sequence"] = 500  # 小于基线 1001

    result = await handler.handle(to_command(CanonicalEvent.model_validate(payload)))

    assert isinstance(result, Ok)
    assert result.value.outcome is ReceiveOutcome.OUT_OF_ORDER
    assert await last_sequence(clean_factory, "c-group-1") == baseline

    snapshot = await counts(clean_factory)
    assert snapshot["messages"] == 2
    assert await message_count(clean_factory, "c-group-1") == 2


# --------------------------------------------------------------------- 用例 7


async def test_transaction_rolls_back_on_failure(clean_factory) -> None:  # type: ignore[no-untyped-def]
    """不提交就退出 → 全部回滚，outbox 无残留。"""
    before = await counts(clean_factory)

    async with SqlAlchemyUnitOfWork(clean_factory) as uow:
        await uow.inbound_events.add_if_absent(
            InboundEventRecord(
                event_id="evt-rollback",
                tenant_id="t1",
                workspace_id="w1",
                channel_type="wechat_desktop",
                channel_instance_id="wx-1",
                conversation_id="c-group-1",
                message_id="m-rb",
                event_type="message.created",
                occurred_at=NOW,
                idempotency_key="wx-1:c-group-1:rb",
                payload={},
            )
        )
        await uow.outbox.add(
            OutboxMessage(
                aggregate_type="conversation",
                aggregate_id="c-group-1",
                event_type="MessageReceived",
                payload={"x": 1},
            )
        )
        await uow.rollback()

    after = await counts(clean_factory)
    assert after == before


async def test_uncommitted_context_rolls_back_automatically(clean_factory) -> None:  # type: ignore[no-untyped-def]
    """忘记 commit 时，__aexit__ 必须回滚而不是提交。"""
    before = await counts(clean_factory)

    async with SqlAlchemyUnitOfWork(clean_factory) as uow:
        await uow.outbox.add(
            OutboxMessage(
                aggregate_type="conversation",
                aggregate_id="c-commitless",
                event_type="ShouldNotPersist",
                payload={},
            )
        )
        # 故意不调用 commit()

    after = await counts(clean_factory)
    assert after == before


# --------------------------------------------------------------------- 用例 8


async def test_all_fixtures_replay_in_order(clean_factory) -> None:  # type: ignore[no-untyped-def]
    handler = handler_for(clean_factory)
    names = sorted(p.name for p in FIXTURE_DIR.glob("*.json"))
    assert len(names) == 5

    for name in names:
        result = await handler.handle(to_command(event_of(name)))
        assert isinstance(result, Ok), name
        assert result.value.duplicate is False, name

    snapshot = await counts(clean_factory)
    # 5 个 fixture 中 f5 是 message.recalled，不产生 messages 行
    assert snapshot["inbound_events"] == 5
    assert snapshot["messages"] == 4
    assert snapshot["conversations"] == 2

    # c-group-1 收到 f1、f3（f5 是撤回事件，不算消息）
    assert await message_count(clean_factory, "c-group-1") == 2
    # c-dm-1 收到 f2、f4
    assert await message_count(clean_factory, "c-dm-1") == 2
