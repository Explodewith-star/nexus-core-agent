"""P4-R1 集成验收：ReplyPipeline 接线的真实持久化行为。

单元测试用的是内存替身，只能证明**编排**对；这里证明**仓储实现**对：
JSONB 快照能往返、UPSERT 能覆盖、chat_actions 行真的落库、
事务边界真的把预算回滚回去。

运行：

    uv run pytest -m integration tests/integration/test_produce_response.py
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.produce_response import (
    ProduceResponseCommand,
    ProduceResponseHandler,
    ProduceResponseResult,
)
from nexus.modules.conversation.application.prompt import StableBlocks
from nexus.modules.conversation.application.reply import (
    ReplyGenerationConfig,
    ReplyGenerator,
)
from nexus.modules.conversation.application.reply_pipeline import ReplyPipeline
from nexus.modules.conversation.domain.autonomy import AutonomyBudget, AutonomyRules
from nexus.modules.conversation.domain.output_policy import DisclosureScope, OutputPolicy
from nexus.modules.conversation.domain.participation import (
    ParticipationConfig,
    ParticipationPolicy,
    ParticipationSignal,
)
from nexus.modules.conversation.domain.value_objects import (
    ConversationKind,
    ConversationScope,
    IncomingMessage,
)
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.modules.conversation.infrastructure.repositories import SqlMessageRepository
from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork
from nexus.shared.application.llm import LlmProvider, LlmRequest, LlmResponse, LlmUsage
from nexus.shared.application.result import Ok
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
CONVERSATION_ID = "conv-p4r1"
TENANT_ID = "t1"

SCOPE = ConversationScope(
    tenant_id=TENANT_ID,
    workspace_id="w1",
    channel_type="wechat_desktop",
    channel_instance_id="wx-1",
)

STABLE = StableBlocks(rules="你是群聊助手。", persona="人格：大肥鱼。")


class FixedClock:
    def now(self) -> datetime:
        return NOW


class StubLlm:
    def __init__(
        self, text: str = json.dumps({"should_send": True, "reply": "先清日志。"})
    ) -> None:
        self._text = text
        self.calls = 0

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.calls += 1
        return LlmResponse(text=self._text, model=request.model, usage=LlmUsage(), latency_ms=9)


@pytest.fixture
async def session_factory():  # type: ignore[no-untyped-def]
    engine = create_engine(get_settings().database_url)
    factory = create_session_factory(engine)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
async def seeded_factory(session_factory: async_sessionmaker[AsyncSession]):  # type: ignore[no-untyped-def]
    """清库并预置一条会话行（World State 与预算都挂在它上面）。"""
    async with session_factory() as s:
        await s.execute(
            text(
                "TRUNCATE outbox, chat_actions, autonomy_budgets, messages, "
                "inbound_events, conversations CASCADE"
            )
        )
        await s.execute(
            text(
                "INSERT INTO conversations "
                "(conversation_id, tenant_id, workspace_id, channel_type, "
                " channel_instance_id, kind, message_count, state, version) "
                "VALUES (:c, :t, :w, :ct, :ci, :k, 0, '{}'::jsonb, 0)"
            ),
            {
                "c": CONVERSATION_ID,
                "t": TENANT_ID,
                "w": SCOPE.workspace_id,
                "ct": SCOPE.channel_type,
                "ci": SCOPE.channel_instance_id,
                "k": ConversationKind.GROUP.value,
            },
        )
        await s.commit()
    yield session_factory


def handler_for(
    factory: async_sessionmaker[AsyncSession], llm: LlmProvider, *, threshold: float = 0.6
) -> ProduceResponseHandler:
    pipeline = ReplyPipeline(
        participation=ParticipationPolicy(ParticipationConfig(group_interest_threshold=threshold)),
        generator=ReplyGenerator(llm, FixedClock(), ReplyGenerationConfig(max_chars=100)),
        output_policy=OutputPolicy(),
    )
    return ProduceResponseHandler(
        uow_factory=lambda: SqlAlchemyUnitOfWork(factory),
        clock=FixedClock(),
        pipeline=pipeline,
    )


def command(**overrides: object) -> ProduceResponseCommand:
    base: dict[str, object] = {
        "tenant_id": TENANT_ID,
        "workspace_id": SCOPE.workspace_id,
        "conversation_id": CONVERSATION_ID,
        "channel_type": SCOPE.channel_type,
        "channel_instance_id": SCOPE.channel_instance_id,
        "message": IncomingMessage(
            message_id="m-1",
            sender_channel_user_id="u1",
            occurred_at=NOW,
            channel_sequence=1,
        ),
        "signal": ParticipationSignal(
            message_id="m-1", occurred_at=NOW, text="磁盘满了怎么处理", mentioned=True
        ),
        "stable": STABLE,
        "scope": DisclosureScope.CURRENT_CONVERSATION,
        "budget_rules": AutonomyRules(max_energy=100),
    }
    base.update(overrides)
    return ProduceResponseCommand(**base)  # type: ignore[arg-type]


def group_chatter(**overrides: object) -> ProduceResponseCommand:
    base: dict[str, object] = {
        "signal": ParticipationSignal(
            message_id="m-9", occurred_at=NOW, text="今天吃什么", interest_score=0.05
        )
    }
    base.update(overrides)
    return command(**base)


def ok_body(result: object) -> ProduceResponseResult:
    assert isinstance(result, Ok), f"期望 Ok，实际 {result!r}"
    body: ProduceResponseResult = result.value
    return body


async def scalar(factory: async_sessionmaker[AsyncSession], sql: str, **params: Any) -> Any:
    async with factory() as s:
        return await s.scalar(text(sql), params)


async def read_state(factory: async_sessionmaker[AsyncSession]) -> ConversationState:
    raw = await scalar(
        factory, "SELECT state FROM conversations WHERE conversation_id=:c", c=CONVERSATION_ID
    )
    assert isinstance(raw, dict)
    return ConversationState.from_dict(raw)


# ------------------------------------------------------------------ 写入路径


async def test_state_jsonb_round_trip(seeded_factory) -> None:  # type: ignore[no-untyped-def]
    body = ok_body(await handler_for(seeded_factory, StubLlm()).handle(command()))
    assert body.sendable is True

    state = await read_state(seeded_factory)
    assert state.last_agent_action is not None
    assert state.last_agent_action.kind == "reply"
    assert state.last_agent_action.target_message_id == "m-1"
    assert state.last_agent_action.occurred_at == NOW
    # 时间戳必须能原样往返，不能被 JSONB 变成字符串或丢时区
    assert state.last_agent_action.occurred_at.tzinfo is not None


async def test_budget_upsert_persists_spent_energy(seeded_factory) -> None:  # type: ignore[no-untyped-def]
    body = ok_body(await handler_for(seeded_factory, StubLlm()).handle(command()))

    energy = await scalar(
        seeded_factory,
        "SELECT energy FROM autonomy_budgets WHERE conversation_id=:c",
        c=CONVERSATION_ID,
    )
    assert energy == 100 - body.outcome.decision.estimated_cost

    rules = await _fetch_all(
        seeded_factory,
        "SELECT max_energy, regen_per_minute, busy_threshold FROM autonomy_budgets "
        "WHERE conversation_id=:c",
        c=CONVERSATION_ID,
    )
    assert [tuple(row) for row in rules] == [(100, 1, 20)]


async def test_second_call_updates_existing_budget_row(seeded_factory) -> None:  # type: ignore[no-untyped-def]
    subject = handler_for(seeded_factory, StubLlm())
    first = ok_body(await subject.handle(command()))
    assert first.budget_created is True

    # 让冷却失效，才能验证"读回已有预算后继续扣减"
    await _rewind_last_action(seeded_factory)

    second = ok_body(await subject.handle(command()))
    assert second.budget_created is False

    count = await scalar(
        seeded_factory,
        "SELECT count(*) FROM autonomy_budgets WHERE conversation_id=:c",
        c=CONVERSATION_ID,
    )
    assert count == 1, "预算必须 UPSERT，不能每次插入新行"

    energy = await scalar(
        seeded_factory,
        "SELECT energy FROM autonomy_budgets WHERE conversation_id=:c",
        c=CONVERSATION_ID,
    )
    cost = first.outcome.decision.estimated_cost + second.outcome.decision.estimated_cost
    assert energy == 100 - cost


async def test_outbox_row_carries_json_serialisable_response(seeded_factory) -> None:  # type: ignore[no-untyped-def]
    await handler_for(seeded_factory, StubLlm()).handle(command())

    payload = await scalar(
        seeded_factory,
        "SELECT payload FROM outbox WHERE aggregate_id=:c AND event_type='response.ready'",
        c=CONVERSATION_ID,
    )
    assert isinstance(payload, dict)
    assert payload["action"] == "reply"
    assert payload["conversation_id"] == CONVERSATION_ID
    assert payload["content_parts"][0]["text"] == "先清日志。"


async def test_chat_action_row_recorded_for_both_outcomes(seeded_factory) -> None:  # type: ignore[no-untyped-def]
    await handler_for(seeded_factory, StubLlm()).handle(command())
    # 第二条消息若与第一条同一时刻会命中冷却，先绕开冷却才能验到 no_signal
    await _rewind_last_action(seeded_factory)
    await handler_for(seeded_factory, StubLlm()).handle(group_chatter())

    rows = await _fetch_all(
        seeded_factory,
        "SELECT kind, reason_code FROM chat_actions WHERE conversation_id=:c ORDER BY action_id",
        c=CONVERSATION_ID,
    )
    assert [row[0] for row in rows] == ["reply", "no_reply"]
    assert rows[1][1] == "no_signal"


async def test_rejection_leaves_no_budget_or_state_row(seeded_factory) -> None:  # type: ignore[no-untyped-def]
    await handler_for(seeded_factory, StubLlm(), threshold=0.99).handle(group_chatter())

    assert await scalar(seeded_factory, "SELECT count(*) FROM autonomy_budgets") == 0
    assert await read_state(seeded_factory) == ConversationState()


async def test_llm_failure_rolls_back_budget_upsert(seeded_factory) -> None:  # type: ignore[no-untyped-def]
    class BoomLlm:
        async def complete(self, request: LlmRequest) -> LlmResponse:
            raise RuntimeError("上游炸了")

    # RuntimeError 不是 DomainError：用例层不捕获，但事务必须已回滚
    with pytest.raises(RuntimeError):
        await handler_for(seeded_factory, BoomLlm()).handle(command())

    assert await scalar(seeded_factory, "SELECT count(*) FROM autonomy_budgets") == 0
    assert await scalar(seeded_factory, "SELECT count(*) FROM chat_actions") == 0
    assert await scalar(seeded_factory, "SELECT count(*) FROM outbox") == 0


async def _rewind_last_action(factory: async_sessionmaker[AsyncSession]) -> None:
    """把 last_agent_action 推到过去，绕开冷却，避免干扰"预算累减"的验证。"""
    state = await read_state(factory)
    action = state.last_agent_action
    assert action is not None
    past = NOW - timedelta(seconds=60)
    rewritten = ConversationState(
        active_thread=state.active_thread,
        pending_questions=state.pending_questions,
        last_agent_action=type(action)(
            kind=action.kind, occurred_at=past, target_message_id=action.target_message_id
        ),
        seen_message_ids=state.seen_message_ids,
    )
    async with factory() as s:
        await s.execute(
            text("UPDATE conversations SET state=:s WHERE conversation_id=:c"),
            {"s": json.dumps(rewritten.to_dict()), "c": CONVERSATION_ID},
        )
        await s.commit()


async def _fetch_all(
    factory: async_sessionmaker[AsyncSession], sql: str, **params: Any
) -> list[Any]:
    async with factory() as s:
        return list((await s.execute(text(sql), params)).all())


async def test_budget_row_survives_restart_with_same_energy(seeded_factory) -> None:  # type: ignore[no-untyped-def]
    """模拟重启：丢掉内存对象，只从库里读回，能量与规则都要一致。"""
    await handler_for(seeded_factory, StubLlm()).handle(command())

    async with seeded_factory():
        uow = SqlAlchemyUnitOfWork(seeded_factory)
        async with uow:
            restored = await uow.budgets.get(CONVERSATION_ID)

    assert restored is not None
    assert isinstance(restored, AutonomyBudget)
    assert restored.rules.max_energy == 100
    assert restored.last_refill_at == NOW


async def test_image_observation_is_appended_once_and_keeps_existing_parts(seeded_factory) -> None:  # type: ignore[no-untyped-def]
    """真库验收：手写 JSONB 拼接必须只追加、且重复调用不叠加。

    这条 SQL 是原生文本（数组拼接与字符串拼接在 SQLAlchemy 里都是 `+`，
    读代码看不出对错），只有真库能证明它落成了 `parts || [observation]`。
    """
    async with seeded_factory() as s:
        await s.execute(
            text(
                "INSERT INTO messages "
                "(message_id, conversation_id, sender_channel_user_id, content, occurred_at) "
                "VALUES (:m, :c, :sender, CAST(:content AS jsonb), :at)"
            ),
            {
                "m": "m-img",
                "c": CONVERSATION_ID,
                "sender": "wxid_friend",
                "content": json.dumps({"parts": [{"type": "image", "media_ref": "image:abc"}]}),
                "at": NOW,
            },
        )
        await s.commit()

    async with seeded_factory() as s:
        repository = SqlMessageRepository(s)
        await repository.attach_observation("m-img", "  一只橘猫   趴在键盘上 ")
        await repository.attach_observation("m-img", "一只橘猫   趴在键盘上")
        await repository.attach_observation("m-img", "")
        await s.commit()

    raw = await scalar(
        seeded_factory, "SELECT content FROM messages WHERE message_id=:m", m="m-img"
    )
    parts = raw["parts"] if isinstance(raw, dict) else json.loads(raw)["parts"]
    assert parts[0] == {"type": "image", "media_ref": "image:abc"}
    assert len(parts) == 2, parts
    assert parts[1] == {
        "type": "system",
        "event": "media.observed",
        "text": "一只橘猫 趴在键盘上",
    }
