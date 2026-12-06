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
from nexus.modules.conversation.application.auto_reply import (
    AutoReplyConfig,
    AutoReplyWorker,
    derive_turn_context,
)
from nexus.modules.conversation.application.ports import HistoryCursor
from nexus.modules.conversation.application.produce_response import ProduceResponseHandler
from nexus.modules.conversation.application.receive_event import ReceiveEventHandler
from nexus.modules.conversation.application.reply import ReplyGenerationConfig, ReplyGenerator
from nexus.modules.conversation.application.reply_pipeline import ReplyPipeline
from nexus.modules.conversation.domain.output_policy import OutputPolicy
from nexus.modules.conversation.domain.participation import (
    ParticipationConfig,
    ParticipationPolicy,
)
from nexus.modules.conversation.domain.voice_policy import VoiceConfig
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.modules.conversation.infrastructure.repositories import (
    SqlChatActionRepository,
    SqlConversationHistoryQuery,
    SqlConversationStateRepository,
    SqlPendingMessageQuery,
)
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
    def __init__(self, text: str | None = None, *, rewrite_text: str | None = None) -> None:
        self._text = text or json.dumps({"should_send": True, "reply": "先清日志再扩容。"})
        self._rewrite_text = rewrite_text
        self.calls = 0
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.calls += 1
        self.requests.append(request)
        body = (self._rewrite_text or self._text) if self.calls > 1 else self._text
        return LlmResponse(text=body, model=request.model, usage=LlmUsage(), latency_ms=5)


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
    history_limit: int = 12,
    merge_quiet: float = 0.0,
    merge_max_messages: int = 5,
    group_controls_enabled: bool = False,
    voice: VoiceConfig | None = None,
) -> AutoReplyWorker:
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
            voice=voice,
        ),
        clock=FixedClock(),
        config=AutoReplyConfig(
            agent_channel_user_id=AGENT,
            agent_display_name="我真的不是肥鱼",
            group_controls_enabled=group_controls_enabled,
            lookback_seconds=lookback,
            history_limit=history_limit,
            # 拟人延迟对断言无意义，只在单元测试里用注入的 sleep 验证
            think_delay_seconds=(0.0, 0.0),
            # 默认关掉聚合，保持既有用例"一条消息一条回复"的前提；
            # 要验证聚合的用例显式传一个很小的静默窗。
            merge_quiet_seconds=merge_quiet,
            merge_max_messages=merge_max_messages,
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


async def test_reply_ledger_uses_sources_not_bubbles_and_strict_same_second_cursor(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    await ingest(
        factory,
        *(
            event(local_id=index, text_body="synthetic", sender="u1" if index < 5 else "u2")
            for index in range(1, 7)
        ),
    )
    async with factory() as session:
        actions = SqlChatActionRepository(session)
        for index, reason in (
            (1, "direct_mention"),
            (3, "continuation"),
            (4, "evidence_recovered"),
            (5, "nudge_reply"),
            (6, "direct_mention"),
        ):
            await actions.record(
                tenant_id=TENANT_ID,
                conversation_id=CONVERSATION_ID,
                kind="reply",
                occurred_at=NOW,
                target_message_id=f"{CONVERSATION_ID}:{index}",
                reason_code=reason,
            )
        await session.commit()
    replies = await SqlConversationHistoryQuery(factory).recent_reply_turns(
        conversation_id=CONVERSATION_ID,
        cursor=HistoryCursor(
            occurred_at=NOW, channel_sequence=6, message_id=f"{CONVERSATION_ID}:6"
        ),
        since=NOW - timedelta(minutes=10),
        limit=3,
    )
    assert [reply.message_id for reply in replies] == [
        f"{CONVERSATION_ID}:{index}" for index in (1, 3, 4)
    ]
    context = derive_turn_context(replies)
    assert context.partner_id == "u1" and context.consecutive_agent_replies == 3


async def test_normal_state_save_and_message_ingest_preserve_group_pause(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    await ingest(factory, event(local_id=1, text_body="synthetic"))
    until = NOW + timedelta(minutes=30)
    async with factory() as session:
        states = SqlConversationStateRepository(session)
        await states.set_group_pause(CONVERSATION_ID, until)
        await session.commit()
    async with factory() as session:
        # A writer holding a pre-control snapshot must not clear the new pause.
        await SqlConversationStateRepository(session).save(CONVERSATION_ID, ConversationState())
        await session.commit()
    await ingest(factory, event(local_id=2, text_body="another message"))
    async with factory() as session:
        states = SqlConversationStateRepository(session)
        state = await states.load(CONVERSATION_ID)
        assert state is not None and state.group_paused_until == until
        await states.set_group_pause(CONVERSATION_ID, None)
        await session.commit()
    async with factory() as session:
        state = await SqlConversationStateRepository(session).load(CONVERSATION_ID)
        assert state is not None and state.group_paused_until is None


async def test_group_pause_resume_and_explicit_call_use_real_state_and_audit(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    llm = StubLlm()
    await ingest(factory, event(local_id=1, text_body="你先潜水吧"))
    assert not (await worker_for(factory, llm, group_controls_enabled=True).run_once()).replied
    assert llm.calls == 0
    assert await action_kinds(factory) == ["no_reply:group_paused"]
    await ingest(factory, event(local_id=2, text_body="继续闲聊", mentions_agent=False))
    result = await worker_for(factory, llm, group_controls_enabled=True).run_once()
    assert not result.replied and result.reason_code == "group_paused"
    await ingest(factory, event(local_id=3, text_body="明确叫你答一个问题"))
    assert (await worker_for(factory, llm, group_controls_enabled=True).run_once()).replied
    await ingest(factory, event(local_id=4, text_body="可以说话了"))
    result = await worker_for(factory, llm, group_controls_enabled=True).run_once()
    assert not result.replied and result.reason_code == "group_resumed"
    assert llm.calls == 1
    assert len(await outbox_types(factory)) == 1
    assert len(await action_kinds(factory)) == 4


async def test_group_supplement_is_generated_once_and_each_message_gets_audit(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    await ingest(
        factory,
        event(local_id=1, text_body="他们欺负我", occurred_at=NOW - timedelta(seconds=13)),
        event(
            local_id=2,
            text_body="帮我主持公道",
            mentions_agent=False,
            occurred_at=NOW - timedelta(seconds=7),
        ),
    )
    llm = StubLlm()
    result = await worker_for(factory, llm, merge_quiet=6).run_once()
    assert result.replied and llm.calls == 1
    # AutoReplyTick reports the reply target first, then its merged predecessors.
    assert result.covered == (f"{CONVERSATION_ID}:2", f"{CONVERSATION_ID}:1")
    prompt = "\n".join(message.content for message in llm.requests[0].messages)
    assert "他们欺负我" in prompt and "帮我主持公道" in prompt
    records = await rows(
        factory, "SELECT target_message_id,kind FROM chat_actions ORDER BY target_message_id"
    )
    assert [(row.target_message_id, row.kind) for row in records] == [
        (f"{CONVERSATION_ID}:1", "merged"),
        (f"{CONVERSATION_ID}:2", "reply"),
    ]
    assert len(await outbox_types(factory)) == 1


async def test_three_alternating_decisions_stop_without_waiting_for_self_recapture(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    llm = StubLlm()
    for index in range(1, 5):
        await ingest(
            factory,
            event(local_id=index, text_body="接着聊这个具体问题", mentions_agent=index == 1),
        )
        result = await worker_for(factory, llm).run_once()
        assert result.replied is (index < 4)
    assert result.reason_code == "continuation_limit"
    assert llm.calls == 3
    await ingest(factory, event(local_id=5, text_body="这次明确叫你"))
    assert (await worker_for(factory, llm).run_once()).replied
    assert llm.calls == 4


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


@pytest.mark.parametrize(
    ("kind", "body", "mentioned"),
    [
        ("group", "@大肥鱼\u2005用语音回我：这家羊杂不错", True),
        ("direct", "我真的不是肥鱼 用语音回我：你认为你最好的朋友是谁？除了我", False),
    ],
)
async def test_addressed_voice_request_writes_one_voice_intent(
    factory: async_sessionmaker[AsyncSession],
    kind: str,
    body: str,
    mentioned: bool,
) -> None:
    llm = StubLlm(
        json.dumps({"should_send": True, "parts": ["语音我发不出来，只能打字", "这家羊杂真不错。"]})
    )
    await ingest(factory, event(local_id=1, text_body=body, kind=kind, mentions_agent=mentioned))
    worker = worker_for(
        factory,
        llm,
        voice=VoiceConfig(enabled=True, min_chars=6, max_chars=45, probability_percent=0),
    )

    assert (await worker.run_once()).replied is True
    await worker.run_once()
    assert llm.calls == 1
    [(payload,)] = await rows(
        factory, "SELECT payload FROM outbox WHERE event_type='response.ready'"
    )
    assert payload["ext"]["voice"]["requested"] == "true"
    assert [part["text"] for part in payload["content_parts"]] == ["这家羊杂真不错。"]


async def test_direct_voice_rewrites_oversize_reply_before_outbox(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    original = "你遇到问题总能想出好几个办法，也肯花心思试清楚。对自己的要求挺高，对朋友也很热心。"
    spoken = "你挺有办法，肯花心思，对朋友也上心。"
    llm = StubLlm(
        json.dumps({"should_send": True, "reply": original}),
        rewrite_text=json.dumps({"should_send": True, "reply": spoken}),
    )
    await ingest(
        factory,
        event(
            local_id=1,
            text_body="用语音回我：说说你对我的印象",
            kind="direct",
            mentions_agent=False,
        ),
    )
    worker = worker_for(
        factory,
        llm,
        voice=VoiceConfig(enabled=True, min_chars=6, max_chars=35, probability_percent=0),
    )

    assert (await worker.run_once()).replied is True
    assert (await worker.run_once()).scanned == 0
    assert llm.calls == 2
    [(payload,)] = await rows(
        factory, "SELECT payload FROM outbox WHERE event_type='response.ready'"
    )
    assert payload["ext"]["voice"]["requested"] == "true"
    assert [part["text"] for part in payload["content_parts"]] == [spoken]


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


# -------------------------------------------------- W5 消息聚合（读完整再回）


async def test_burst_becomes_one_reply_and_three_ledger_rows(factory) -> None:  # type: ignore[no-untyped-def]
    """连发 3 条 → 1 次生成、1 条回复、3 行审计。

    两个都容易写错、而且写错后很难察觉的点：

    * **每条消息都必须有一行 ``chat_actions``**，否则 ``find_pending`` 会把它们
      再挑出来重判一遍，同一条消息反复烧模型调用；
    * **只有批尾那行是 ``reply``**，其余是 ``merged``——配额按 ``kind='reply'``
      计数，给每条都写 ``reply`` 会让"合并 3 条"被记成消耗 3 次。
    """
    llm = StubLlm()
    await ingest(
        factory,
        event(local_id=11, text_body="我想问下"),
        event(local_id=12, text_body="服务器磁盘满了"),
        event(local_id=13, text_body="怎么处理"),
    )

    tick = await worker_for(factory, llm, merge_quiet=0.01).run_once()

    assert llm.calls == 1, "一批只生成一次"
    assert tick.message_id == f"{CONVERSATION_ID}:13", "回复对象是批尾"
    assert tick.covered == (
        f"{CONVERSATION_ID}:13",
        f"{CONVERSATION_ID}:11",
        f"{CONVERSATION_ID}:12",
    )
    assert tick.merged == 2

    kinds = await action_kinds(factory)
    assert kinds.count("reply:direct_mention") == 1
    assert kinds.count("merged:merged_into:conv-auto:13") == 2
    assert await outbox_types(factory) == ["response.ready"], "一次生成只投递一条回复"

    # 配额只认 reply 行：这一步错了，用户会重新遇到"我问了好几句它只回一次"
    reply_rows = await rows(factory, "SELECT count(*) AS n FROM chat_actions WHERE kind = 'reply'")
    assert reply_rows[0].n == 1


async def test_merged_messages_are_not_pending_afterwards(factory) -> None:  # type: ignore[no-untyped-def]
    """合并过的消息不能再出现在待处理队列里——否则会被无限重判。"""
    llm = StubLlm()
    await ingest(
        factory,
        event(local_id=21, text_body="一"),
        event(local_id=22, text_body="二"),
    )
    worker = worker_for(factory, llm, merge_quiet=0.01)
    await worker.run_once()

    second = await worker.run_once()

    assert second.message_id is None, "没有剩余待处理消息"
    assert llm.calls == 1, "第二轮不能再调一次模型"


async def test_turn_overflow_is_recorded_not_dropped(factory) -> None:  # type: ignore[no-untyped-def]
    """超过单批上限的消息记 ``merged_overflow``：它们是"这条我想过没有"的标记。"""
    llm = StubLlm()
    await ingest(
        factory,
        *[event(local_id=30 + index, text_body=f"第{index}句") for index in range(1, 4)],
    )

    await worker_for(factory, llm, merge_quiet=0.01, merge_max_messages=2).run_once()

    kinds = await action_kinds(factory)
    assert "merged:merged_overflow" in kinds
    assert len(kinds) == 3, "批内每条都要留痕，一条都不能少"


# ------------------------------------------------------------ 对话历史装配


async def test_second_message_sees_first_exchange_in_prompt(factory) -> None:  # type: ignore[no-untyped-def]
    """第二轮必须能看到第一轮的问答。

    没有历史时，带指代的问题（"那要是清完还满呢"）模型只能靠猜——
    这正是用户实测反馈"答非所问"的根因。

    注意 Agent 自己那句话的来源：平台不往 ``messages`` 写自己的回复，
    它是由通道**回采**微信本地数据库（自己发出的消息也在库里）后作为
    普通 ``message.created`` 事件报上来的。因此这里显式模拟这次回采，
    否则测的就不是真实数据流。时间要按真实先后给——回采一定晚于原消息。
    """
    llm = StubLlm()
    await ingest(
        factory,
        event(local_id=1, text_body="磁盘满了怎么处理", occurred_at=NOW),
        event(local_id=2, text_body="那要是清完还满呢", occurred_at=NOW + timedelta(seconds=10)),
    )
    worker = worker_for(factory, llm)

    await worker.run_once()
    # 通道回采：Agent 刚发出去的那条，sender 是自己，时间在第一问与第二问之间
    await ingest(
        factory,
        event(
            local_id=100,
            text_body="先清日志再扩容。",
            sender=AGENT,
            mentions_agent=False,
            occurred_at=NOW + timedelta(seconds=5),
        ),
    )
    await worker.run_once()

    assert llm.calls == 2
    first_prompt = "\n".join(m.content for m in llm.requests[0].messages)
    second_prompt = "\n".join(m.content for m in llm.requests[1].messages)
    assert "磁盘满了怎么处理" in second_prompt
    assert "我: 先清日志再扩容。" in second_prompt, "Agent 自己上一轮的答案也要在历史里"
    # 第一轮没有历史区（本轮消息当然在 Prompt 里，要排除历史段再看）
    assert "## 最近对话" not in first_prompt
    assert "## 最近对话" in second_prompt


async def test_same_second_messages_are_ordered_by_channel_sequence(factory) -> None:  # type: ignore[no-untyped-def]
    """同一秒内的多条消息必须能正确定序。

    微信 ``create_time`` 只到秒，两条消息的 ``occurred_at`` 会完全相同。
    两个方向都错过：
    * ``occurred_at < before`` → 上一条被排掉，历史永远是空的；
    * ``occurred_at <= before`` + 只排除当前 id → 下一条（"未来的问题"）
      被算进历史，模型看到还没轮到的问题就会答非所问。
    """
    llm = StubLlm()
    same_second = NOW
    await ingest(
        factory,
        event(local_id=1, text_body="第一句", occurred_at=same_second),
        event(local_id=2, text_body="第二句", occurred_at=same_second),
        event(local_id=3, text_body="第三句", occurred_at=same_second),
    )
    worker = worker_for(factory, llm)

    await worker.run_once()  # 处理 :1
    await worker.run_once()  # 处理 :2
    await worker.run_once()  # 处理 :3

    second_prompt = "\n".join(m.content for m in llm.requests[1].messages)
    third_prompt = "\n".join(m.content for m in llm.requests[2].messages)
    # 处理 :2 时，历史里只能有 :1
    assert "第一句" in second_prompt
    assert "第三句" not in second_prompt, "还没轮到的消息不能出现在历史里"
    # 处理 :3 时，历史里应有 :1 和 :2
    assert "第一句" in third_prompt
    assert "第二句" in third_prompt


async def test_history_excludes_the_message_being_replied(factory) -> None:  # type: ignore[no-untyped-def]
    """当前这条消息不能同时出现在「历史」和「本轮」里，否则会答两遍。"""
    llm = StubLlm()
    await ingest(
        factory,
        event(local_id=1, text_body="磁盘满了怎么处理"),
        event(local_id=2, text_body="那要是清完还满呢"),
    )
    worker = worker_for(factory, llm)

    await worker.run_once()
    await worker.run_once()

    second_prompt = "\n".join(m.content for m in llm.requests[1].messages)
    history_part = second_prompt.split("## 本轮要求")[0]
    assert "那要是清完还满呢" not in history_part


async def test_direct_conversation_prompt_carries_direct_rules(factory) -> None:  # type: ignore[no-untyped-def]
    """私聊的系统提示必须是「自然对话」那份，不能是群聊答疑那份。"""
    llm = StubLlm()
    await ingest(
        factory,
        event(local_id=5, text_body="晚上好啊", kind="direct", mentions_agent=False),
    )

    await worker_for(factory, llm).run_once()

    system_prompt = next(m.content for m in llm.requests[0].messages if m.role.value == "system")
    assert "寒暄" in system_prompt
    assert "只回答与工作、技术相关的具体问题" not in system_prompt
