"""话头扫描的真库验收（P5）。

`find_open_threads` 用的是 Postgres 的 `DISTINCT ON`，这是整个 P5 里唯一
一段无法用单测覆盖的逻辑——它取的是"每个会话的最后一条消息"，而"最后一条"
在微信这种**时间戳只到秒**的数据上很容易取错。取错了的后果是她以为对方
最后说的是上一句，于是主动接一句风马牛不相及的话。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.domain.value_objects import ConversationKind
from nexus.modules.conversation.infrastructure.repositories import SqlPendingMessageQuery
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

TENANT = "t1"
INSTANCE = "wx-threads"
NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
DIRECT = "conv_thread_direct"
GROUP = "conv_thread_group"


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
        for conversation in (DIRECT, GROUP):
            await s.execute(
                text("DELETE FROM messages WHERE conversation_id = :c"), {"c": conversation}
            )
            await s.execute(
                text("DELETE FROM conversations WHERE conversation_id = :c"), {"c": conversation}
            )
        await s.commit()


@pytest.fixture
async def clean(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[None]:
    await _wipe(session_factory)
    yield
    await _wipe(session_factory)


async def _conversation(
    session_factory: async_sessionmaker[AsyncSession], conversation_id: str, kind: str
) -> None:
    async with session_factory() as s:
        await s.execute(
            text(
                "INSERT INTO conversations (conversation_id, tenant_id, channel_type, "
                "channel_instance_id, kind, title) VALUES (:c, :t, 'wechat_desktop', "
                ":i, :k, '测试')"
            ),
            {"c": conversation_id, "t": TENANT, "i": INSTANCE, "k": kind},
        )
        await s.commit()


async def _message(
    session_factory: async_sessionmaker[AsyncSession],
    conversation_id: str,
    *,
    index: int,
    body: str,
    sender: str,
    occurred_at: datetime,
    sequence: int | None = None,
) -> None:
    async with session_factory() as s:
        await s.execute(
            text(
                "INSERT INTO messages (message_id, conversation_id, channel_sequence, "
                "sender_channel_user_id, content, occurred_at) "
                "VALUES (:m, :c, :s, :u, CAST(:body AS jsonb), :o)"
            ),
            {
                "m": f"{conversation_id}:{index}",
                "c": conversation_id,
                "s": sequence if sequence is not None else index,
                "u": sender,
                "body": json.dumps({"parts": [{"type": "text", "text": body}]}, ensure_ascii=False),
                "o": occurred_at,
            },
        )
        await s.commit()


async def test_returns_last_message_of_each_direct_conversation(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    await _conversation(session_factory, DIRECT, "direct")
    await _message(
        session_factory,
        DIRECT,
        index=1,
        body="早上好",
        sender="wxid_a",
        occurred_at=NOW - timedelta(hours=3),
    )
    await _message(
        session_factory,
        DIRECT,
        index=2,
        body="你在干嘛呀",
        sender="wxid_a",
        occurred_at=NOW - timedelta(hours=1),
    )

    threads = await SqlPendingMessageQuery(session_factory).find_open_threads(
        since=NOW - timedelta(days=3), limit=10
    )

    mine = [item for item in threads if item.conversation_id == DIRECT]
    assert len(mine) == 1
    assert mine[0].message_id == f"{DIRECT}:2"
    assert mine[0].conversation_kind is ConversationKind.DIRECT


async def test_same_second_messages_are_ordered_by_sequence(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """微信 `create_time` 只到秒，**同一秒内两条消息只能靠渠道序号定序**。

    取错"最后一条"的后果是她以为对方最后说的是上一句，于是主动接一句
    风马牛不相及的话。
    """
    await _conversation(session_factory, DIRECT, "direct")
    same_second = NOW - timedelta(hours=2)
    await _message(
        session_factory,
        DIRECT,
        index=1,
        body="先说第一句",
        sender="wxid_a",
        occurred_at=same_second,
        sequence=7,
    )
    await _message(
        session_factory,
        DIRECT,
        index=2,
        body="你在干嘛呀",
        sender="wxid_a",
        occurred_at=same_second,
        sequence=8,
    )

    threads = await SqlPendingMessageQuery(session_factory).find_open_threads(
        since=NOW - timedelta(days=3), limit=10
    )

    mine = [item for item in threads if item.conversation_id == DIRECT]
    assert [item.message_id for item in mine] == [f"{DIRECT}:2"]


async def test_group_conversations_are_excluded(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """群聊一律不返回：主动在群里抛话题是最强的机器指纹，本期不做。"""
    await _conversation(session_factory, GROUP, "group")
    await _message(
        session_factory,
        GROUP,
        index=1,
        body="有人知道吗",
        sender="wxid_a",
        occurred_at=NOW - timedelta(hours=2),
    )

    threads = await SqlPendingMessageQuery(session_factory).find_open_threads(
        since=NOW - timedelta(days=3), limit=10
    )

    assert all(item.conversation_kind is ConversationKind.DIRECT for item in threads)
    assert not [item for item in threads if item.conversation_id == GROUP]


async def test_messages_before_since_are_excluded(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    await _conversation(session_factory, DIRECT, "direct")
    await _message(
        session_factory,
        DIRECT,
        index=1,
        body="很久以前的问句呀",
        sender="wxid_a",
        occurred_at=NOW - timedelta(days=30),
    )

    threads = await SqlPendingMessageQuery(session_factory).find_open_threads(
        since=NOW - timedelta(days=3), limit=10
    )

    assert not [item for item in threads if item.conversation_id == DIRECT]
