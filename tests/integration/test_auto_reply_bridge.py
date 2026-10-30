"""自动回复桥接的集成验收：从「事件入库」到「回复进 outbox」真的连上了。

单元测试用的是内存替身，只证明编排对；这里证明**真实 SQL 与真实 UoW** 下：

* ``find_pending`` 的 ``NOT EXISTS`` 反连接真的能挑出未决策的消息，
  并且决策过的（含 ``no_reply``）不会被重复挑中；
* Agent 自己发的消息被 ``exclude_sender`` 挡在外面，不会自问自答；
* 一轮 ``run_once`` 之后 outbox 里真的有 ``response.ready``，
  ``chat_actions`` 里真的有决策记录。

运行：

    uv run pytest -m integration tests/integration/test_auto_reply_bridge.py
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.contracts.canonical_event import CanonicalEvent
from nexus.modules.conversation.application.auto_reply import AutoReplyConfig, AutoReplyWorker
from nexus.modules.conversation.application.produce_response import ProduceResponseHandler
from nexus.modules.conversation.application.receive_event import ReceiveEventHandler
from nexus.modules.conversation.application.reply import ReplyGenerationConfig, ReplyGenerator
from nexus.modules.conversation.application.reply_pipeline import ReplyPipeline
from nexus.modules.conversation.domain.output_policy import OutputPolicy
from nexus.modules.conversation.domain.participation import (
    ParticipationConfig,
    ParticipationPolicy,
)
from nexus.modules.conversation.infrastructure.repositories import SqlPendingMessageQuery
from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork
from nexus.modules.conversation.interface.mapping import to_command
from nexus.shared.application.llm import LlmProvider, LlmRequest, LlmResponse, LlmUsage
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 31, 0, 30, tzinfo=UTC)
AGENT = "wxid_self"
CONVERSATION_ID = "conv-auto"
TENANT_ID = "t1"


class FixedClock:
    def now(self) -> datetime:
        return NOW


class StubLlm:
    def __init__(self, text: str | None = None) -> None:
        self._text = text or json.dumps({"should_send": True, "reply": "先清日志再扩容。"})
        self.calls = 0

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.calls += 1
        return LlmResponse(text=self._text, model=request.model, usage=LlmUsage(), latency_ms=5)


@pytest.fixture
async def factory():  # type: ignore[no-untyped-def]
    engine = create_engine(get_settings().database_url)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as s:
            await s.execute(
                text(
                    "TRUNCATE outbox, chat_actions, autonomy_budgets, messages, "
                    "inbound_events, conversations CASCADE"
                )
            )
            await s.commit()
        yield session_factory
    finally:
        await engine.dispose()


def event(
    *,
    local_id: int,
    text_body: str,
    sender: str = "wxid_friend",
    mentions_agent: bool = True,
    kind: str = "group",
    occurred_at: datetime = NOW,
) -> CanonicalEvent:
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "event_id": f"wx-1:{CONVERSATION_ID}:{local_id}",
        "event_type": "message.created",
        "occurred_at": occurred_at.isoformat(),
        "scope": {"tenant_id": TENANT_ID, "workspace_id": "w1"},
        "channel": {
            "channel_type": "wechat_desktop",
            "channel_instance_id": "wx-1",
            "adapter_name": "wechat-desktop",
        },
        "conversation": {"conversation_id": CONVERSATION_ID, "kind": kind, "title": "运维群"},
        "message": {
            "message_id": f"{CONVERSATION_ID}:{local_id}",
            "channel_sequence": local_id,
        },
        "sender": {"channel_user_id": sender},
        "content_parts": [{"type": "text", "text": text_body}],
        "idempotency_key": f"wx-1:{CONVERSATION_ID}:{local_id}",
    }
    if mentions_agent:
        payload["mentions"] = [{"kind": "user", "channel_user_id": AGENT}]
    return CanonicalEvent.model_validate(payload)


async def ingest(factory: async_sessionmaker[AsyncSession], *events: CanonicalEvent) -> None:
    """走真实的 ``/events`` 用例把事件写进去。"""
    handler = ReceiveEventHandler(
        uow_factory=lambda: SqlAlchemyUnitOfWork(factory), clock=FixedClock()
    )
    for item in events:
        result = await handler.handle(to_command(item))
        assert result.is_ok is True


def worker_for(
    factory: async_sessionmaker[AsyncSession],
    llm: LlmProvider,
    *,
    lookback: int = 300,
) -> AutoReplyWorker:
    pipeline = ReplyPipeline(
        participation=ParticipationPolicy(ParticipationConfig()),
        generator=ReplyGenerator(llm, FixedClock(), ReplyGenerationConfig(max_chars=100)),
        output_policy=OutputPolicy(),
    )
    return AutoReplyWorker(
        source=SqlPendingMessageQuery(factory),
        produce=ProduceResponseHandler(
            uow_factory=lambda: SqlAlchemyUnitOfWork(factory),
            clock=FixedClock(),
            pipeline=pipeline,
        ),
        clock=FixedClock(),
        config=AutoReplyConfig(
            agent_channel_user_id=AGENT,
            lookback_seconds=lookback,
            # 拟人延迟对断言无意义，只在单元测试里用注入的 sleep 验证
            think_delay_seconds=(0.0, 0.0),
        ),
    )


async def rows(factory: async_sessionmaker[AsyncSession], sql: str) -> Sequence[Any]:
    async with factory() as s:
        return (await s.execute(text(sql))).all()


async def action_kinds(factory: async_sessionmaker[AsyncSession]) -> list[str]:
    result = await rows(factory, "SELECT kind, reason_code FROM chat_actions ORDER BY action_id")
    return [f"{row.kind}:{row.reason_code}" for row in result]


async def outbox_types(factory: async_sessionmaker[AsyncSession]) -> list[str]:
    """只取回复事件：``ReceiveEventHandler`` 自己也会往 outbox 写 MessageReceived。"""
    result = await rows(
        factory, "SELECT event_type FROM outbox WHERE event_type = 'response.ready'"
    )
    return [row.event_type for row in result]


# ------------------------------------------------------------------ 主路径


async def test_mentioned_message_triggers_reply_end_to_end(factory) -> None:  # type: ignore[no-untyped-def]
    llm = StubLlm()
    await ingest(factory, event(local_id=1, text_body="磁盘满了怎么处理"))

    tick = await worker_for(factory, llm).run_once()

    assert tick.message_id == f"{CONVERSATION_ID}:1"
    assert tick.replied is True
    assert tick.reason_code == "direct_mention"
    assert llm.calls == 1
    assert await outbox_types(factory) == ["response.ready"]
    assert await action_kinds(factory) == ["reply:direct_mention"]


async def test_decided_message_is_not_processed_twice(factory) -> None:  # type: ignore[no-untyped-def]
    """``chat_actions`` 就是"已决策"标记，第二轮必须扫不到它。"""
    llm = StubLlm()
    await ingest(factory, event(local_id=1, text_body="磁盘满了怎么处理"))
    worker = worker_for(factory, llm)

    await worker.run_once()
    second = await worker.run_once()

    assert second.scanned == 0
    assert llm.calls == 1, "同一条消息只该调用一次模型"
    assert len(await outbox_types(factory)) == 1


async def test_silent_decision_is_also_marked_and_never_resent(factory) -> None:  # type: ignore[no-untyped-def]
    """no_reply 也必须留痕，否则同一条闲聊消息会被反复决策。"""
    llm = StubLlm()
    await ingest(
        factory,
        event(local_id=2, text_body="今天中午吃什么", mentions_agent=False),
    )
    worker = worker_for(factory, llm)

    first = await worker.run_once()
    second = await worker.run_once()

    assert first.replied is False
    assert first.reason_code == "no_signal"
    assert second.scanned == 0
    assert llm.calls == 0, "规则判定不回复时不该白白调用模型"
    assert await outbox_types(factory) == []
    assert await action_kinds(factory) == ["no_reply:no_signal"]


async def test_own_message_is_excluded(factory) -> None:  # type: ignore[no-untyped-def]
    """Agent 自己刚说出去的话不能被当成新问题，否则会自问自答无限循环。"""
    llm = StubLlm()
    await ingest(
        factory,
        event(local_id=3, text_body="先清日志再扩容。", sender=AGENT, mentions_agent=False),
    )

    tick = await worker_for(factory, llm).run_once()

    assert tick.scanned == 0
    assert llm.calls == 0
    assert await action_kinds(factory) == []


async def test_old_message_outside_lookback_is_ignored(factory) -> None:  # type: ignore[no-untyped-def]
    """启动时不该把历史积压一次性回掉：三天前的消息今天突然被回很危险。"""
    llm = StubLlm()
    await ingest(
        factory,
        event(
            local_id=1,
            text_body="磁盘满了怎么处理",
            occurred_at=NOW - timedelta(hours=72),
        ),
    )

    tick = await worker_for(factory, llm, lookback=300).run_once()

    assert tick.scanned == 0
    assert llm.calls == 0


async def test_oldest_pending_message_wins(factory) -> None:  # type: ignore[no-untyped-def]
    """积压时按 occurred_at 先后处理，避免"后到的先回"。"""
    llm = StubLlm()
    await ingest(
        factory,
        event(local_id=1, text_body="第一条问题"),
        event(local_id=2, text_body="第二条问题"),
    )
    worker = worker_for(factory, llm)

    first = await worker.run_once()
    second = await worker.run_once()

    assert first.message_id == f"{CONVERSATION_ID}:1"
    assert second.message_id == f"{CONVERSATION_ID}:2"
    assert llm.calls == 2
    assert len(await outbox_types(factory)) == 2


async def test_direct_message_is_directed_without_mention(factory) -> None:  # type: ignore[no-untyped-def]
    llm = StubLlm()
    await ingest(
        factory,
        event(local_id=4, text_body="在吗，帮我看个问题", kind="direct", mentions_agent=False),
    )

    tick = await worker_for(factory, llm).run_once()

    assert tick.replied is True
    assert tick.reason_code == "direct_message"
