"""心智状态的全链路集成验收：worker → produce → 真库四张表。

**为什么必须有这一条**：`MindService` 的单测用内存替身，只证明"编排对"；
`SqlAgentMindRepository` 的集成测试只证明"单个仓储能写"。
两者都对，中间那段仍然可能断——项目里已经在 P1-R2（先 message 后 conversation）
和 P5（先 fact 后 candidate）上各栽过一次外键顺序，两次都是"内存替身全绿、真库一炸"。

这里跑真正的 `AutoReplyWorker.run_once()`：一条私聊消息进来，走完
参与决策 → 生成 → 证据核验 → 审计 → outbox → **心情演化 + 关系演化 + 独白落库**，
然后断言四张表里真的有了该有的行。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.contracts.canonical_event import CanonicalEvent
from nexus.modules.conversation.application.auto_reply import AutoReplyConfig, AutoReplyWorker
from nexus.modules.conversation.application.mind import MindConfig, MindService
from nexus.modules.conversation.application.produce_response import ProduceResponseHandler
from nexus.modules.conversation.application.receive_event import ReceiveEventHandler
from nexus.modules.conversation.application.reply import ReplyGenerationConfig, ReplyGenerator
from nexus.modules.conversation.application.reply_pipeline import ReplyPipeline
from nexus.modules.conversation.domain.mind import Mood
from nexus.modules.conversation.domain.output_policy import OutputPolicy
from nexus.modules.conversation.domain.participation import (
    ParticipationConfig,
    ParticipationPolicy,
)
from nexus.modules.conversation.infrastructure.repositories import (
    SqlConversationHistoryQuery,
    SqlPendingMessageQuery,
)
from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork
from nexus.modules.conversation.interface.mapping import to_command
from nexus.shared.application.llm import LlmProvider, LlmRequest, LlmResponse, LlmUsage
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
AGENT = "wxid_self"
FRIEND = "wxid_friend"
CONVERSATION_ID = "conv-mind"
TENANT_ID = "t1"


class FixedClock:
    def now(self) -> datetime:
        return NOW


class StubLlm:
    """返回带 ``thought`` / ``feeling`` 的完整输出。

    ``feeling=hurt`` 是刻意的：只有真的被冒犯时心情才会明显偏离基线，
    用 ``neutral`` 测出来的"状态写入成功"说明不了任何事。
    """

    def __init__(self, feeling: str = "hurt") -> None:
        self._payload = json.dumps(
            {
                "should_send": True,
                "thought": "又来这套，随他吧。",
                "feeling": feeling,
                "reply": "行，你说什么就是什么。",
                "reason": "被贬低",
            },
            ensure_ascii=False,
        )
        self.calls = 0

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.calls += 1
        return LlmResponse(text=self._payload, model=request.model, usage=LlmUsage(), latency_ms=5)


@pytest.fixture
async def factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(get_settings().database_url)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as s:
            await s.execute(
                text(
                    "TRUNCATE outbox, chat_actions, autonomy_budgets, messages, "
                    "inbound_events, conversations, agent_moods, relationship_states, "
                    "agent_thoughts, agent_reflections CASCADE"
                )
            )
            await s.commit()
        yield session_factory
    finally:
        await engine.dispose()


def event(*, local_id: int, body: str, kind: str = "direct") -> CanonicalEvent:
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "event_id": f"wx-1:{CONVERSATION_ID}:{local_id}",
        "event_type": "message.created",
        "occurred_at": NOW.isoformat(),
        "scope": {"tenant_id": TENANT_ID, "workspace_id": "w1"},
        "channel": {
            "channel_type": "wechat_desktop",
            "channel_instance_id": "wx-1",
            "adapter_name": "wechat-desktop",
        },
        "conversation": {
            "conversation_id": CONVERSATION_ID,
            "kind": kind,
            "title": "私聊" if kind == "direct" else "群",
        },
        "message": {"message_id": f"{CONVERSATION_ID}:{local_id}", "channel_sequence": local_id},
        "sender": {"channel_user_id": FRIEND},
        "content_parts": [{"type": "text", "text": body}],
        "idempotency_key": f"wx-1:{CONVERSATION_ID}:{local_id}",
        "mentions": [{"kind": "user", "channel_user_id": AGENT}],
    }
    return CanonicalEvent.model_validate(payload)


async def ingest(factory: async_sessionmaker[AsyncSession], *events: CanonicalEvent) -> None:
    handler = ReceiveEventHandler(
        uow_factory=lambda: SqlAlchemyUnitOfWork(factory), clock=FixedClock()
    )
    for item in events:
        assert (await handler.handle(to_command(item))).is_ok is True


def worker_for(factory: async_sessionmaker[AsyncSession], llm: LlmProvider) -> AutoReplyWorker:
    pipeline = ReplyPipeline(
        participation=ParticipationPolicy(ParticipationConfig()),
        generator=ReplyGenerator(llm, FixedClock(), ReplyGenerationConfig(max_chars=100)),
        output_policy=OutputPolicy(),
    )
    return AutoReplyWorker(
        source=SqlPendingMessageQuery(factory),
        history=SqlConversationHistoryQuery(factory),
        produce=ProduceResponseHandler(
            uow_factory=lambda: SqlAlchemyUnitOfWork(factory),
            clock=FixedClock(),
            pipeline=pipeline,
            mind=MindService(MindConfig(enabled=True, agent_id=AGENT, utc_offset_hours=8.0)),
        ),
        clock=FixedClock(),
        config=AutoReplyConfig(
            agent_channel_user_id=AGENT,
            lookback_seconds=300,
            history_limit=12,
            think_delay_seconds=(0.0, 0.0),
            merge_quiet_seconds=0.0,
        ),
    )


async def rows(
    factory: async_sessionmaker[AsyncSession], sql: str, params: dict[str, Any] | None = None
) -> Sequence[Any]:
    async with factory() as s:
        return (await s.execute(text(sql), params or {})).all()


async def test_reply_evolves_mood_and_records_thought(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    await ingest(factory, event(local_id=1, body="你就是个机器人，回得真死板"))

    tick = await worker_for(factory, StubLlm(feeling="hurt")).run_once()

    assert tick.replied is True

    moods = await rows(
        factory,
        "SELECT valence, arousal, patience FROM agent_moods WHERE agent_id = :a",
        {"a": AGENT},
    )
    assert len(moods) == 1, "心情必须落一行（单行状态，upsert 不是 append）"
    # hurt 的增量是 (-0.30, +0.12, -0.30)
    assert float(moods[0][0]) < -0.2
    assert float(moods[0][2]) < 0.5

    relationships = await rows(
        factory, "SELECT channel_user_id, interaction_count FROM relationship_states"
    )
    assert len(relationships) == 1
    assert relationships[0][0] == FRIEND
    assert relationships[0][1] == 1

    thoughts = await rows(factory, "SELECT thought, appraisal, message_id FROM agent_thoughts")
    assert len(thoughts) == 1
    assert thoughts[0][0] == "又来这套，随他吧。"
    assert thoughts[0][1] == "hurt"
    assert thoughts[0][2] == f"{CONVERSATION_ID}:1"


async def test_second_reply_accumulates_on_same_mood_row(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """两轮之后仍然只有一行心情，且偏离更大——状态是累积的，不是每轮覆盖成一样。"""
    worker = worker_for(factory, StubLlm(feeling="hurt"))

    await ingest(factory, event(local_id=1, body="你就是个机器人"))
    await worker.run_once()
    first = await rows(factory, "SELECT valence FROM agent_moods")
    assert len(first) == 1

    await ingest(factory, event(local_id=2, body="说你呢，死板得要命"))
    await worker.run_once()

    moods = await rows(factory, "SELECT valence FROM agent_moods")
    relationships = await rows(factory, "SELECT interaction_count FROM relationship_states")

    assert len(moods) == 1
    assert len(relationships) == 1
    assert float(moods[0][0]) < float(first[0][0]), "连续被冒犯必须更糟，不是每次都回到同一点"
    assert relationships[0][0] == 2


async def test_disabled_mind_writes_nothing(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """总开关关掉时必须是**一个字都不写**，不能"写了但没注入"。"""
    pipeline = ReplyPipeline(
        participation=ParticipationPolicy(ParticipationConfig()),
        generator=ReplyGenerator(StubLlm(), FixedClock(), ReplyGenerationConfig(max_chars=100)),
        output_policy=OutputPolicy(),
    )
    worker = AutoReplyWorker(
        source=SqlPendingMessageQuery(factory),
        history=SqlConversationHistoryQuery(factory),
        produce=ProduceResponseHandler(
            uow_factory=lambda: SqlAlchemyUnitOfWork(factory),
            clock=FixedClock(),
            pipeline=pipeline,
            mind=None,
        ),
        clock=FixedClock(),
        config=AutoReplyConfig(
            agent_channel_user_id=AGENT,
            lookback_seconds=300,
            history_limit=12,
            think_delay_seconds=(0.0, 0.0),
            merge_quiet_seconds=0.0,
        ),
    )

    await ingest(factory, event(local_id=1, body="你就是个机器人"))
    tick = await worker.run_once()

    assert tick.replied is True
    assert await rows(factory, "SELECT 1 FROM agent_moods") == []
    assert await rows(factory, "SELECT 1 FROM relationship_states") == []
    assert await rows(factory, "SELECT 1 FROM agent_thoughts") == []


async def test_mood_returned_to_baseline_by_decay_is_written_back(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """隔了很久再来的那一轮，落库的值应该已经衰减回基线附近。

    这条守的是"加载时先 settle 再叠增量"那个顺序——写反了（先叠再 settle）
    会把三小时前那次不愉快也按"刚刚"算，症状是她一直缓不过来。
    """
    from nexus.modules.conversation.domain.mind import (
        PATIENCE_HALF_LIFE,
        VALENCE_HALF_LIFE,
    )

    old = NOW - VALENCE_HALF_LIFE * 4
    async with factory() as s:
        await s.execute(
            text(
                "INSERT INTO agent_moods (agent_id, valence, arousal, patience, updated_at) "
                "VALUES (:a, -1.0, 0.9, 0.0, :t)"
            ),
            {"a": AGENT, "t": old},
        )
        await s.commit()

    await ingest(factory, event(local_id=1, body="早"))
    await worker_for(factory, StubLlm(feeling="neutral")).run_once()

    moods = await rows(factory, "SELECT valence, patience FROM agent_moods")
    assert float(moods[0][0]) > -0.1, f"半衰期 {VALENCE_HALF_LIFE} × 4 之后该回到基线"
    assert float(moods[0][1]) > 0.65, f"耐心半衰期只有 {PATIENCE_HALF_LIFE}"
    assert Mood(valence=float(moods[0][0]), patience=float(moods[0][1])).explain() != "心情很差"
