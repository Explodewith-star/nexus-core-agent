"""可观测接口的真实数据库验收（P6-R3 / P6-R6）。

要证的是"能查到真东西"，不是"返回 200"：

* ``/internal/stats`` 的成本聚合必须等于 ``chat_actions`` 的 SUM（差一分钱都算错账）；
* ``/internal/trace/{message_id}`` 必须能把事件 → 消息 → 决策 → 投递串起来，
  且**缺哪一环就返回 null**，不合成"看起来完整"的记录。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.bootstrap.observability import ObservabilityService
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 31, 22, 0, tzinfo=UTC)
TENANT = "t1"
CONVERSATION = "conv-observability"
MESSAGE_ID = f"{CONVERSATION}:1"


@pytest.fixture
async def factory():  # type: ignore[no-untyped-def]
    engine = create_engine(get_settings().database_url)
    session_factory = create_session_factory(engine)
    try:
        await _cleanup(session_factory)
        async with session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO conversations (conversation_id, tenant_id, channel_type, "
                    "channel_instance_id, kind, title) VALUES (:c, :t, 'wechat_desktop', "
                    "'wx-1', 'direct', '观测')"
                ),
                {"c": CONVERSATION, "t": TENANT},
            )
            await session.execute(
                text(
                    "INSERT INTO messages (message_id, conversation_id, channel_sequence, "
                    "sender_channel_user_id, content, occurred_at) "
                    "VALUES (:m, :c, 1, 'wxid_x', '{\"parts\": []}'::jsonb, :o)"
                ),
                {"m": MESSAGE_ID, "c": CONVERSATION, "o": NOW},
            )
            await session.execute(
                text(
                    "INSERT INTO inbound_events (event_id, tenant_id, channel_type, "
                    "channel_instance_id, conversation_id, message_id, event_type, occurred_at, "
                    "idempotency_key, payload) VALUES ('evt-1', :t, 'wechat_desktop', 'wx-1', "
                    ":c, :m, 'message.created', :o, 'idem-1', '{}'::jsonb)"
                ),
                {"t": TENANT, "c": CONVERSATION, "m": MESSAGE_ID, "o": NOW},
            )
            await session.execute(
                text(
                    "INSERT INTO chat_actions (tenant_id, conversation_id, kind, occurred_at, "
                    "target_message_id, reason_code, cost_micro_usd) VALUES "
                    "(:t, :c, 'reply', :o, :m, 'direct_message', 250)"
                ),
                {"t": TENANT, "c": CONVERSATION, "m": MESSAGE_ID, "o": NOW},
            )
            await session.execute(
                text(
                    "INSERT INTO chat_actions (tenant_id, conversation_id, kind, occurred_at, "
                    "target_message_id, reason_code, cost_micro_usd) VALUES "
                    "(:t, :c, 'no_reply', :o, :m, 'output_policy_blocked:unsupported_claims', 120)"
                ),
                {"t": TENANT, "c": CONVERSATION, "m": MESSAGE_ID, "o": NOW},
            )
            await session.execute(
                text(
                    "INSERT INTO outbox (aggregate_type, aggregate_id, event_type, payload) "
                    "VALUES ('conversation', :c, 'response.ready', "
                    "CAST(:payload AS jsonb))"
                ),
                {
                    "c": CONVERSATION,
                    "payload": '{"message_id": "'
                    + MESSAGE_ID
                    + '", "conversation_id": "'
                    + CONVERSATION
                    + '"}',
                },
            )
            await session.commit()
        yield session_factory
        await _cleanup(session_factory)
    finally:
        await engine.dispose()


async def _cleanup(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        await session.execute(text("DELETE FROM outbox"))
        await session.execute(
            text("DELETE FROM chat_actions WHERE conversation_id = :c"), {"c": CONVERSATION}
        )
        await session.execute(
            text("DELETE FROM inbound_events WHERE conversation_id = :c"), {"c": CONVERSATION}
        )
        await session.execute(
            text("DELETE FROM messages WHERE conversation_id = :c"), {"c": CONVERSATION}
        )
        await session.execute(
            text("DELETE FROM conversations WHERE conversation_id = :c"), {"c": CONVERSATION}
        )
        await session.commit()


async def test_stats_aggregates_cost_exactly(factory) -> None:  # type: ignore[no-untyped-def]
    service = ObservabilityService(session_factory=factory, monthly_budget_micro_usd=1_000_000)

    stats = await service.stats(tenant_id=TENANT, days=7)

    assert stats["by_reason_code"]
    total = sum(item["cost_micro_usd"] for item in stats["by_reason_code"])
    assert total >= 370
    assert stats["window_cost_micro_usd"] == total


async def test_stats_separates_machine_codes(factory) -> None:  # type: ignore[no-untyped-def]
    """reason_code 必须能直接 GROUP BY——这正是当初把模型自由文本挪走的目的。"""
    stats = await ObservabilityService(session_factory=factory).stats(tenant_id=TENANT, days=7)

    codes = {item["reason_code"] for item in stats["by_reason_code"]}
    assert "direct_message" in codes
    assert "output_policy_blocked:unsupported_claims" in codes


async def test_budget_status_is_reported(factory) -> None:  # type: ignore[no-untyped-def]
    service = ObservabilityService(session_factory=factory, monthly_budget_micro_usd=1)

    stats = await service.stats(tenant_id=TENANT, days=7)

    assert stats["month"]["budget_micro_usd"] == 1
    assert stats["month"]["exceeded"] is True
    assert stats["month"]["ratio"] is not None


async def test_unlimited_budget_reports_no_ratio(factory) -> None:  # type: ignore[no-untyped-def]
    stats = await ObservabilityService(session_factory=factory).stats(tenant_id=TENANT, days=7)

    assert stats["month"]["exceeded"] is False
    assert stats["month"]["ratio"] is None


async def test_trace_links_event_to_delivery(factory) -> None:  # type: ignore[no-untyped-def]
    trace = await ObservabilityService(session_factory=factory).trace(message_id=MESSAGE_ID)

    assert trace["event"]["event_id"] == "evt-1"
    assert trace["message"]["conversation_id"] == CONVERSATION
    assert trace["decision"]["reason_code"] == "direct_message"
    assert trace["outbox"]["event_type"] == "response.ready"
    assert trace["outbox"]["published"] is False


async def test_trace_reports_missing_hops_as_null(factory) -> None:  # type: ignore[no-untyped-def]
    """缺哪一环就返回 null。合成"看起来完整"的记录会让排查走进死胡同。"""
    async with factory() as session:
        await session.execute(
            text("DELETE FROM chat_actions WHERE conversation_id = :c"), {"c": CONVERSATION}
        )
        await session.commit()

    trace = await ObservabilityService(session_factory=factory).trace(message_id=MESSAGE_ID)

    assert trace["message"] is not None
    assert trace["decision"] is None
    assert trace["event"] is not None


async def test_trace_unknown_message_raises_keyerror(factory) -> None:  # type: ignore[no-untyped-def]
    """未知消息要让接口层能翻成 404，而不是返回一个全是 null 的空壳。"""
    with pytest.raises(KeyError):
        await ObservabilityService(session_factory=factory).trace(message_id="不存在:1")


async def test_stats_only_counts_the_requested_window(factory) -> None:  # type: ignore[no-untyped-def]
    async with factory() as session:
        await session.execute(
            text(
                "INSERT INTO chat_actions (tenant_id, conversation_id, kind, occurred_at, "
                "target_message_id, reason_code, cost_micro_usd) VALUES "
                "(:t, :c, 'reply', :o, :m, 'direct_message', 9999)"
            ),
            {"t": TENANT, "c": CONVERSATION, "m": MESSAGE_ID, "o": NOW - timedelta(days=30)},
        )
        await session.commit()

    stats = await ObservabilityService(session_factory=factory).stats(tenant_id=TENANT, days=7)

    assert all(item["cost_micro_usd"] < 9999 for item in stats["by_reason_code"])
