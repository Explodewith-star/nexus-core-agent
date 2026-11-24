"""`people_named_in` 的真库验收：别名必须能认出人来。

2026-11-24 实测事故：用户问「少萝是谁」「羊驼是谁」她答不知道，而这两个名字
都清清楚楚写在 `person_aliases` 里（少萝 → 茶云、羊驼大王 → 本人）。
原因是这个名字检测读的是 `social_names`——那张表是"本人许可的称呼"，
全表只有 5 行、3 行是句子碎片、且按会话隔离。

这里钉住三件事：别名能命中、只认本会话出现过的人（R1 红线）、
别的会话的人不会被搬进来。

插入的消息时间放在 10 天前：worker 的 `find_pending` 只看最近 300 秒，
所以平台服务开着跑这条用例也不会被当成新消息。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.infrastructure.social import SqlNamedPeopleQuery
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

TENANT = "t1"
INSTANCE = "wx-named"
GROUP = "conv_named_group"
OTHER_GROUP = "conv_named_other"
NOW = datetime.now(UTC)
WHEN = NOW - timedelta(days=10)
CHAYUN = "wxid_chayun_named"
CAMEL = "wxid_camel_named"
STRANGER = "wxid_stranger_named"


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
        for conversation in (GROUP, OTHER_GROUP):
            await s.execute(
                text("DELETE FROM person_aliases WHERE channel_user_id IN (:a, :b, :c)"),
                {"a": CHAYUN, "b": CAMEL, "c": STRANGER},
            )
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
    index: int,
    sender: str,
) -> None:
    async with session_factory() as s:
        await s.execute(
            text(
                "INSERT INTO conversations (conversation_id, tenant_id, channel_type, "
                "channel_instance_id, kind, title) VALUES (:c, :t, 'wechat_desktop', "
                ":i, 'group', '测试') ON CONFLICT (conversation_id) DO NOTHING"
            ),
            {"c": conversation_id, "t": TENANT, "i": INSTANCE},
        )
        await s.execute(
            text(
                "INSERT INTO messages (message_id, conversation_id, channel_sequence, "
                "sender_channel_user_id, content, occurred_at) "
                "VALUES (:m, :c, :s, :u, CAST(:body AS jsonb), :o)"
            ),
            {
                "m": f"{conversation_id}:{index}",
                "c": conversation_id,
                "s": index,
                "u": sender,
                "body": json.dumps({"parts": [{"type": "text", "text": "说话"}]}),
                "o": WHEN,
            },
        )
        await s.commit()


async def _alias(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    alias: str,
    channel_user_id: str,
    conversation_id: str = GROUP,
) -> None:
    async with session_factory() as s:
        await s.execute(
            text(
                "INSERT INTO messages (message_id, conversation_id, channel_sequence, "
                "sender_channel_user_id, content, occurred_at) "
                "VALUES (:m, :c, 99, :u, CAST(:body AS jsonb), :o) "
                "ON CONFLICT (message_id) DO NOTHING"
            ),
            {
                "m": f"{conversation_id}:99",
                "c": conversation_id,
                "u": channel_user_id,
                "body": json.dumps({"parts": [{"type": "text", "text": "介绍"}]}),
                "o": WHEN,
            },
        )
        await s.execute(
            text(
                "INSERT INTO person_aliases "
                "(tenant_id, channel_instance_id, alias, channel_user_id, confidence, "
                "source_message_id, valid_from) "
                "VALUES (:t, :i, :a, :u, 1.0, :m, :v) "
                "ON CONFLICT (tenant_id, channel_instance_id, alias, channel_user_id) "
                "DO NOTHING"
            ),
            {
                "t": TENANT,
                "i": INSTANCE,
                "a": alias,
                "u": channel_user_id,
                "m": f"{conversation_id}:99",
                "v": WHEN,
            },
        )
        await s.commit()


async def test_alias_from_person_aliases_is_recognised(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """「少萝是谁」必须能认出人——这正是今天答"不知道"的那个问题。"""
    await _seed(session_factory, index=1, sender=CHAYUN)
    await _alias(session_factory, alias="少萝", channel_user_id=CHAYUN)

    found = await SqlNamedPeopleQuery(session_factory).people_named_in(
        conversation_id=GROUP, text="少萝是谁"
    )

    assert ("少萝", CHAYUN) in found


async def test_display_name_alias_and_longest_first(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """同时出现两个称呼时长的优先：「松洋师傅」比「洋哥」更具体。"""
    await _seed(session_factory, index=1, sender=CAMEL)
    await _alias(session_factory, alias="羊驼大王", channel_user_id=CAMEL)
    await _alias(session_factory, alias="羊驼", channel_user_id=CAMEL)

    found = await SqlNamedPeopleQuery(session_factory).people_named_in(
        conversation_id=GROUP, text="羊驼大王昨天说什么了"
    )

    assert found and found[0][0] == "羊驼大王"


async def test_people_from_other_conversations_never_leak(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """别的群认识的人不能搬进这个群（R1 红线）。"""
    await _seed(session_factory, conversation_id=OTHER_GROUP, index=1, sender=STRANGER)
    await _alias(
        session_factory, alias="老王", channel_user_id=STRANGER, conversation_id=OTHER_GROUP
    )
    await _seed(session_factory, index=1, sender=CHAYUN)

    found = await SqlNamedPeopleQuery(session_factory).people_named_in(
        conversation_id=GROUP, text="老王是谁"
    )

    assert found == ()


async def test_short_form_of_a_long_alias_is_recognised(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """「羊驼」要能认出「羊驼大王」——真人不会用全称说话。

    2026-11-24 实测：问「羊驼是谁」她答不知道，而她明明认得羊驼大王。
    """
    await _seed(session_factory, index=1, sender=CAMEL)
    await _alias(session_factory, alias="羊驼大王", channel_user_id=CAMEL)

    found = await SqlNamedPeopleQuery(session_factory).people_named_in(
        conversation_id=GROUP, text="羊驼是谁"
    )

    assert found == (("羊驼大王", CAMEL),)


async def test_exact_name_beats_a_longer_one_for_the_same_person(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """用户说「茶云」就用「茶云」回话，别把「茶云萝莉」扣上去。"""
    await _seed(session_factory, index=1, sender=CHAYUN)
    await _alias(session_factory, alias="茶云", channel_user_id=CHAYUN)
    await _alias(session_factory, alias="茶云萝莉", channel_user_id=CHAYUN)

    found = await SqlNamedPeopleQuery(session_factory).people_named_in(
        conversation_id=GROUP, text="茶云是谁"
    )

    assert found == (("茶云", CHAYUN),)


async def test_short_prefix_of_a_long_name_does_not_false_positive(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """「冬天好冷」不能命中「冬天的大粉丝」——短叫法只放宽到全名的一半长度。"""
    await _seed(session_factory, index=1, sender=STRANGER)
    await _alias(session_factory, alias="冬天的大粉丝", channel_user_id=STRANGER)

    found = await SqlNamedPeopleQuery(session_factory).people_named_in(
        conversation_id=GROUP, text="冬天好冷啊"
    )

    assert found == ()


async def test_unknown_name_returns_nothing(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    await _seed(session_factory, index=1, sender=CHAYUN)

    found = await SqlNamedPeopleQuery(session_factory).people_named_in(
        conversation_id=GROUP, text="今天吃什么"
    )

    assert found == ()
