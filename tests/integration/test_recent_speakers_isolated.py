"""`recent_speakers` 的真库验收：能 @ 谁，和他刚才说没说话是两件事。

2026-11-24 实测事故：用户让她 @ 李孬蛋，她答「@不了，他不在我能叫到的名单里」。
李孬蛋在那个群有 431 条历史消息（最近一条 13:40），但 10:52 那一轮他恰好没说话，
而候选名单只取 Prompt 那十几条历史 → 必然漏掉他。

这条用例钉住三件事：回看窗口够长、按最后发言时间倒序、被遗忘挡住的消息不算数。

**插入的消息时间放在 10 天前**：worker 的 `find_pending` 只看最近 300 秒，
所以平台服务开着跑这条用例也不会被她当成新消息去回复。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.infrastructure.repositories import (
    SqlConversationHistoryQuery,
)
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

TENANT = "t1"
INSTANCE = "wx-speakers"
GROUP = "conv_speakers_group"
NOW = datetime.now(UTC)
TEN_DAYS_AGO = NOW - timedelta(days=10)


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
        await s.execute(text("DELETE FROM conversations WHERE conversation_id = :c"), {"c": GROUP})
        await s.commit()


@pytest.fixture
async def clean(session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[None]:
    await _wipe(session_factory)
    yield
    await _wipe(session_factory)


async def _seed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    index: int,
    sender: str,
    days_ago: float,
) -> str:
    message_id = f"{GROUP}:{index}"
    occurred_at = NOW - timedelta(days=days_ago)
    async with session_factory() as s:
        await s.execute(
            text(
                "INSERT INTO conversations (conversation_id, tenant_id, channel_type, "
                "channel_instance_id, kind, title) VALUES (:c, :t, 'wechat_desktop', "
                ":i, 'group', '测试') ON CONFLICT (conversation_id) DO NOTHING"
            ),
            {"c": GROUP, "t": TENANT, "i": INSTANCE},
        )
        await s.execute(
            text(
                "INSERT INTO messages (message_id, conversation_id, channel_sequence, "
                "sender_channel_user_id, content, occurred_at) "
                "VALUES (:m, :c, :s, :u, CAST(:body AS jsonb), :o)"
            ),
            {
                "m": message_id,
                "c": GROUP,
                "s": index,
                "u": sender,
                "body": json.dumps({"parts": [{"type": "text", "text": "说话"}]}),
                "o": occurred_at,
            },
        )
        await s.commit()
    return message_id


async def test_person_who_spoke_days_ago_is_still_a_candidate(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """10 天前说过话的人仍然算"这个群里有他"——"认得"不等于"刚说过话"。"""
    await _seed(session_factory, index=1, sender="wxid_old", days_ago=10)
    await _seed(session_factory, index=2, sender="wxid_recent", days_ago=0.01)

    speakers = await SqlConversationHistoryQuery(session_factory).recent_speakers(
        conversation_id=GROUP, since=NOW - timedelta(days=30), limit=12
    )

    assert list(speakers) == ["wxid_recent", "wxid_old"], "按最后发言时间倒序"


async def test_window_is_respected(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """超出回看窗口的人不算：他们在群里可能早就不在了。"""
    await _seed(session_factory, index=1, sender="wxid_ancient", days_ago=200)

    speakers = await SqlConversationHistoryQuery(session_factory).recent_speakers(
        conversation_id=GROUP, since=NOW - timedelta(days=30), limit=12
    )

    assert list(speakers) == []


async def test_forgotten_messages_do_not_resurrect_a_speaker(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """被遗忘挡住的消息不该让人重新出现在"可 @ 名单"里。"""
    message_id = await _seed(session_factory, index=1, sender="wxid_forgotten", days_ago=2)
    async with session_factory() as s:
        await s.execute(
            text(
                "INSERT INTO episode_source_blocks (message_id, tenant_id, reason_code) "
                "VALUES (:m, :t, 'forgotten') ON CONFLICT DO NOTHING"
            ),
            {"m": message_id, "t": TENANT},
        )
        await s.commit()

    speakers = await SqlConversationHistoryQuery(session_factory).recent_speakers(
        conversation_id=GROUP, since=NOW - timedelta(days=30), limit=12
    )

    assert list(speakers) == []
