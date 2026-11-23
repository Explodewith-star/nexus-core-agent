"""轮次水位（L1）的真库验收。

`last_agent_speech_at` 是"她上一次真的说出话是什么时候"，水位判定全靠它。
它读的是 ``social_deliveries.delivered_at`` 而不是 ``chat_actions.occurred_at``：
后者是"决定要说"的时刻，比真正开口早几十秒（打字时间），而"她在打字期间
到达的消息"恰好落在这一段里——用错字段，2026-11-23 那次连回两条的 bug 就修不掉。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.infrastructure.repositories import SqlSendLedgerQuery
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

TENANT = "t1"
INSTANCE = "wx-watermark"
AGENT = "wxid_self"
GROUP = "conv_watermark_group"
OTHER = "conv_watermark_other"
NOW = datetime(2026, 11, 23, 21, 49, 20, tzinfo=UTC)


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(get_settings().database_url)
    factory = create_session_factory(engine)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _wipe(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as s:
        for conversation in (GROUP, OTHER):
            await s.execute(
                text("DELETE FROM conversations WHERE conversation_id = :c"), {"c": conversation}
            )
        await s.commit()


@pytest.fixture
async def clean(session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[None]:
    await _wipe(session_factory)
    yield
    await _wipe(session_factory)


async def _seed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    conversation_id: str = GROUP,
    delivered_at: datetime | None = NOW,
    status: str = "delivered",
) -> None:
    async with session_factory() as s:
        await s.execute(
            text(
                "INSERT INTO conversations (conversation_id, tenant_id, channel_type, "
                "channel_instance_id, kind, title) VALUES (:c, :t, 'wechat_desktop', "
                ":i, 'group', '测试')"
            ),
            {"c": conversation_id, "t": TENANT, "i": INSTANCE},
        )
        await s.execute(
            text(
                "INSERT INTO messages (message_id, conversation_id, channel_sequence, "
                "sender_channel_user_id, content, occurred_at) "
                "VALUES (:m, :c, 1, :u, CAST(:body AS jsonb), :o)"
            ),
            {
                "m": f"{conversation_id}:1",
                "c": conversation_id,
                "u": "wxid_friend",
                "body": json.dumps({"parts": [{"type": "text", "text": "看图"}]}),
                "o": NOW - timedelta(minutes=1),
            },
        )
        await s.execute(
            text(
                "INSERT INTO social_deliveries (response_id, source_message_id, tenant_id, "
                "channel_type, channel_instance_id, agent_id, user_id, conversation_id, "
                "expected_parts, received_ids, appraisal, queued_at, delivered_at, status) "
                "VALUES (:r, :m, :t, 'wechat_desktop', :i, :a, :u, :c, '[]'::jsonb, "
                "'[]'::jsonb, 'neutral', :q, :d, :s)"
            ),
            {
                "r": f"resp:{conversation_id}:1",
                "m": f"{conversation_id}:1",
                "t": TENANT,
                "i": INSTANCE,
                "a": AGENT,
                "u": "wxid_friend",
                "c": conversation_id,
                "q": NOW - timedelta(seconds=40),
                "d": delivered_at,
                "s": status,
            },
        )
        await s.commit()


async def test_watermark_is_the_delivery_time_not_the_decision_time(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """投递时刻晚于决策时刻 40 秒：水位必须是投递那个。

    真实数据里两者差几十秒（打字时间），而"她在打字期间到达的消息"
    恰好落在这一段——用决策时刻判，那些消息会被算成下一轮。
    """
    await _seed(session_factory, delivered_at=NOW)

    watermark = await SqlSendLedgerQuery(session_factory).last_agent_speech_at(
        conversation_id=GROUP
    )

    assert watermark == NOW


async def test_undelivered_row_is_not_a_spoken_message(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """发送失败/过期的那条没被听见，不能算她说过话。"""
    await _seed(session_factory, delivered_at=None, status="expired")

    watermark = await SqlSendLedgerQuery(session_factory).last_agent_speech_at(
        conversation_id=GROUP
    )

    assert watermark is None


async def test_other_conversations_do_not_leak_in(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """水位是单会话的：别的群她说过话，不影响这个群的判定。"""
    await _seed(session_factory, conversation_id=OTHER, delivered_at=NOW)

    watermark = await SqlSendLedgerQuery(session_factory).last_agent_speech_at(
        conversation_id=GROUP
    )

    assert watermark is None
