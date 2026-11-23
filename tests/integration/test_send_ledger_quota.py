"""W2 集成验收：发送配额的数据源真的能算对。

单测证明了策略是纯函数，这里证明**它拿到的流水是对的**——``chat_actions``
里 ``kind='reply'`` 的行才是"说过话"，``no_reply`` 不算；``interest_match``
才是主动。这些判断错一个，配额就会拦错方向。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.domain.send_quota import (
    SendKind,
    SendQuotaConfig,
    SendQuotaPolicy,
    SendScope,
)
from nexus.modules.conversation.infrastructure.repositories import SqlSendLedgerQuery
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
CONVERSATION = "conv-quota-1"


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(get_settings().database_url)
    factory = create_session_factory(engine)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
async def clean(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[None]:
    async def wipe() -> None:
        async with session_factory() as s:
            await s.execute(text("TRUNCATE chat_actions"))
            await s.commit()

    await wipe()
    yield
    await wipe()


async def add_action(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    occurred_at: datetime,
    kind: str = "reply",
    reason_code: str = "direct_mention",
    conversation_id: str = CONVERSATION,
) -> None:
    async with session_factory() as s:
        await s.execute(
            text(
                "INSERT INTO chat_actions "
                "(tenant_id, conversation_id, kind, reason_code, occurred_at) "
                "VALUES ('t1', :cid, :kind, :rc, :at)"
            ),
            {"cid": conversation_id, "kind": kind, "rc": reason_code, "at": occurred_at},
        )
        await s.commit()


async def test_reply_rows_are_read_and_no_reply_is_ignored(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    await add_action(session_factory, occurred_at=NOW - timedelta(minutes=10))
    await add_action(session_factory, occurred_at=NOW - timedelta(minutes=5), kind="no_reply")

    records = await SqlSendLedgerQuery(session_factory).recent_sends(
        conversation_id=CONVERSATION, since=NOW - timedelta(hours=24)
    )

    assert len(records) == 1, "no_reply 不是说话，不能算进配额"


async def test_interest_match_is_billed_as_proactive(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    await add_action(session_factory, occurred_at=NOW - timedelta(minutes=10))
    await add_action(
        session_factory,
        occurred_at=NOW - timedelta(minutes=5),
        reason_code="interest_match",
    )

    records = await SqlSendLedgerQuery(session_factory).recent_sends(
        conversation_id=CONVERSATION, since=NOW - timedelta(hours=24)
    )

    kinds = sorted(r.kind.value for r in records)
    assert kinds == [SendKind.PASSIVE.value, SendKind.PROACTIVE.value]


async def test_follow_up_is_billed_as_proactive(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """P5 主动接话头也必须算主动额度。

    这里漏过一次：账本原先只认 ``interest_match``，于是 ``follow_up`` 被记成
    被动，``proactive_daily=1`` 永远数不到它——症状是"她一天之内反复主动找你"，
    而配额日志显示一切正常。
    """
    await add_action(
        session_factory,
        occurred_at=NOW - timedelta(minutes=5),
        reason_code="follow_up",
    )

    records = await SqlSendLedgerQuery(session_factory).recent_sends(
        conversation_id=CONVERSATION, since=NOW - timedelta(hours=24)
    )

    assert [r.kind.value for r in records] == [SendKind.PROACTIVE.value]


async def test_continuation_is_billed_as_ambient(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """对话延续记自发（ambient），既不是主动也不是被动。

    它不算主动：那是对方挑起的对话，不该吃掉"一天主动开口一次"的额度。
    但它也不能记被动——记被动等于"只要有人说话我就能说"，2026-11-23 那个群
    两分钟六条就是从这条缝里漏出去的。真正的约束在 ``ambient_*`` 短窗口预算。
    """
    await add_action(
        session_factory,
        occurred_at=NOW - timedelta(minutes=5),
        reason_code="continuation",
    )

    records = await SqlSendLedgerQuery(session_factory).recent_sends(
        conversation_id=CONVERSATION, since=NOW - timedelta(hours=24)
    )

    assert [r.kind.value for r in records] == [SendKind.AMBIENT.value]


async def test_count_proactive_spans_all_conversations(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """全局兜底额度必须跨会话计数。

    只数当前会话的话，这条上限永远不会触发——而它存在的理由正是
    "群变多了以后总量不该线性放大"。
    """
    for other in ("conv-a", "conv-b", "conv-c"):
        await add_action(
            session_factory,
            occurred_at=NOW - timedelta(minutes=5),
            reason_code="interest_match",
            conversation_id=other,
        )
    await add_action(session_factory, occurred_at=NOW - timedelta(minutes=5))

    total = await SqlSendLedgerQuery(session_factory).count_proactive(
        since=NOW - timedelta(hours=24)
    )

    assert total == 3


async def test_count_proactive_ignores_shadow_and_no_reply(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """影子记录与"决定不回"都不能算进主动额度。

    影子模式一条都没真发；如果它占额度，观察期一过、切到真发时
    额度已经被虚拟的发完了。
    """
    await add_action(
        session_factory,
        occurred_at=NOW - timedelta(minutes=5),
        kind="no_reply",
        reason_code="interest_shadow",
    )
    await add_action(
        session_factory,
        occurred_at=NOW - timedelta(minutes=5),
        kind="no_reply",
        reason_code="interest_match",
    )

    total = await SqlSendLedgerQuery(session_factory).count_proactive(
        since=NOW - timedelta(hours=24)
    )

    assert total == 0


async def test_rows_outside_the_window_are_excluded(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    await add_action(session_factory, occurred_at=NOW - timedelta(hours=30))
    await add_action(session_factory, occurred_at=NOW - timedelta(hours=1))

    records = await SqlSendLedgerQuery(session_factory).recent_sends(
        conversation_id=CONVERSATION, since=NOW - timedelta(hours=24)
    )

    assert len(records) == 1


async def test_other_conversations_never_leak_in(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """配额是"单会话"的：别的群聊说再多也不该消耗这里的额度。"""
    await add_action(session_factory, occurred_at=NOW - timedelta(minutes=5))
    await add_action(
        session_factory,
        occurred_at=NOW - timedelta(minutes=4),
        conversation_id="conv-other",
    )

    records = await SqlSendLedgerQuery(session_factory).recent_sends(
        conversation_id=CONVERSATION, since=NOW - timedelta(hours=24)
    )

    assert len(records) == 1


async def test_fourth_reply_in_a_group_trips_the_hourly_cap(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """真库 → 真查询 → 真策略，走一遍完整链路。

    上限显式配成 3，不跟默认值走：这条用例要钉住的是"刚好到上限"这个
    边界，而默认值会随真实使用调整。
    """
    for minutes in (50, 30, 10):
        await add_action(session_factory, occurred_at=NOW - timedelta(minutes=minutes))

    records = await SqlSendLedgerQuery(session_factory).recent_sends(
        conversation_id=CONVERSATION, since=NOW - timedelta(hours=24)
    )
    decision = SendQuotaPolicy(SendQuotaConfig(group_hourly=3)).decide(
        records, kind=SendKind.PASSIVE, scope=SendScope.GROUP, now=NOW
    )

    assert decision.allowed is False
