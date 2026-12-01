"""情节记忆召回的真实 SQL 验收：pgvector 写入、近邻查询、rerank 重排。

单元测试证明不了这一类问题——它全在 SQL 与驱动边界上：

* ``CAST(:vec AS vector)`` 能不能被 asyncpg 正确编码（文本字面量而不是数组绑定）；
* ``CAST(:exclude AS text[])`` 的数组绑定是否成立；
* ``<=>`` 的距离是否真的按余弦相似度排序；
* ``uq_embeddings_object`` 是否真的挡住重复写入。

另外单独验证成本行为：**已索引过的消息不能再花一次嵌入调用**。
唯一约束能兜住正确性，兜不住钱。

运行：

    uv run pytest -m integration tests/integration/test_episodic_recall.py
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.auto_reply import render_recalled
from nexus.modules.conversation.application.ports import HistoryMessage
from nexus.modules.conversation.infrastructure.recall import SqlEpisodicRecall
from nexus.modules.conversation.infrastructure.repositories import SqlMemoryLearningPolicyStore
from nexus.shared.application.embedding import (
    EmbeddingCallError,
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingUsage,
)
from nexus.shared.application.rerank import RerankHit, RerankRequest, RerankResponse
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 31, 20, 0, tzinfo=UTC)
TENANT = "t1"
CONVERSATION = "conv-recall"
DIMENSION = 1024

#: 关键词 → 向量轴。假嵌入不追求语义，只要能造出"相似的更近"这个关系。
_AXES = {"摄影": 0, "跑步": 1, "做饭": 2}


class KeywordEmbedding:
    """确定性假嵌入：按关键词命中给轴加权，其余为 0。

    用真模型做集成测试会让"测试因为余额不足而红"，而这里要验的是
    pgvector 与 SQL 的正确性，与模型质量无关。
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    @property
    def model_id(self) -> str:
        return "fake-embed"

    @property
    def model_revision(self) -> str:
        return "rev-1"

    @property
    def dimension(self) -> int:
        return DIMENSION

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        self.calls.append(request.inputs)
        return EmbeddingResponse(
            vectors=tuple(_vector_for(item) for item in request.inputs),
            model_id=self.model_id,
            model_revision=self.model_revision,
            dimension=DIMENSION,
            usage=EmbeddingUsage(input_tokens=len(request.inputs)),
        )


def _vector_for(text_body: str) -> tuple[float, ...]:
    values = [0.0] * DIMENSION
    for keyword, axis in _AXES.items():
        if keyword in text_body:
            values[axis] = 1.0
    if not any(values):
        # 没有命中任何关键词时用第 100 轴兜底，避免零向量导致
        # 余弦距离无定义（pgvector 会返回 NaN 而不是报错）。
        values[100] = 1.0
    length = math.sqrt(sum(value * value for value in values))
    return tuple(value / length for value in values)


class FixedReranker:
    """按预置顺序重排，用来验证"最终顺序由 reranker 决定"。

    只改善排序、不做过滤——这正是选型文档给 reranker 划的边界。
    """

    def __init__(self, order: Sequence[str], *, fail: bool = False) -> None:
        self._order = order
        self._fail = fail
        self.calls = 0

    @property
    def model_id(self) -> str:
        return "fake-rerank"

    async def rerank(self, request: RerankRequest) -> RerankResponse:
        self.calls += 1
        if self._fail:
            raise RerankHitError("rerank 挂了")
        known = {document.doc_id for document in request.documents}
        return RerankResponse(
            hits=tuple(
                RerankHit(doc_id=doc_id, score=1.0 - index / 10)
                for index, doc_id in enumerate(self._order)
                if doc_id in known
            ),
            attempt_count=1,
        )


class RerankHitError(RuntimeError):
    pass


def message(
    local_id: int,
    body: str,
    *,
    seconds: int = 0,
    sender: str = "wxid_friend",
    conversation_id: str = CONVERSATION,
) -> HistoryMessage:
    return HistoryMessage(
        message_id=f"{conversation_id}:{local_id}",
        sender_channel_user_id=sender,
        occurred_at=NOW + timedelta(seconds=seconds),
        content={"parts": [{"type": "text", "text": body}]},
    )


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
                    "'wx-1', 'direct', '测试') ON CONFLICT DO NOTHING"
                ),
                {"c": CONVERSATION, "t": TENANT},
            )
            await session.commit()
        yield session_factory
        await _cleanup(session_factory)
    finally:
        await engine.dispose()


async def _cleanup(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        await session.execute(text("DELETE FROM embeddings WHERE tenant_id = :t"), {"t": TENANT})
        await session.execute(
            text("DELETE FROM messages WHERE conversation_id = :c"), {"c": CONVERSATION}
        )
        await session.execute(
            text("DELETE FROM conversations WHERE conversation_id = :c"), {"c": CONVERSATION}
        )
        await session.commit()


async def _seed_messages(
    session_factory: async_sessionmaker[AsyncSession],
    *items: HistoryMessage,
    conversation_id: str = CONVERSATION,
) -> None:
    async with session_factory() as session:
        for index, item in enumerate(items):
            await session.execute(
                text(
                    "INSERT INTO messages (message_id, conversation_id, channel_sequence, "
                    "sender_channel_user_id, content, occurred_at) "
                    "VALUES (:m, :c, :s, :u, CAST(:body AS jsonb), :o)"
                ),
                {
                    "m": item.message_id,
                    "c": conversation_id,
                    "s": index + 1,
                    "u": item.sender_channel_user_id,
                    "body": _json(item.content),
                    "o": item.occurred_at,
                },
            )
        await session.commit()


def _json(content: object) -> str:
    import json

    return json.dumps(content, ensure_ascii=False)


async def _embedding_count(session_factory: async_sessionmaker[AsyncSession]) -> int:
    async with session_factory() as session:
        return int(
            (
                await session.execute(
                    text("SELECT count(*) FROM embeddings WHERE tenant_id = :t"), {"t": TENANT}
                )
            ).scalar_one()
        )


# ------------------------------------------------------------------- 写入


async def test_index_writes_vectors_then_skips_duplicates(factory) -> None:  # type: ignore[no-untyped-def]
    """第二次索引同样的消息不能再花一次嵌入调用。

    ``uq_embeddings_object`` 能兜住重复行，但兜不住成本——消息被通道重投
    时，"查一下已存在"比"插进去被约束挡住"便宜得多。
    """
    item = message(1, "我最近在学摄影")
    await _seed_messages(factory, item)
    embedding = KeywordEmbedding()
    recall = SqlEpisodicRecall(factory, embedding=embedding)

    first = await recall.index(tenant_id=TENANT, conversation_id=CONVERSATION, messages=(item,))
    second = await recall.index(tenant_id=TENANT, conversation_id=CONVERSATION, messages=(item,))

    assert first == 1
    assert second == 0
    assert len(embedding.calls) == 1
    assert await _embedding_count(factory) == 1


async def test_short_messages_are_not_indexed(factory) -> None:  # type: ignore[no-untyped-def]
    """「嗯」「哈哈」这类没有语义，索引它们只会在近邻查询里挤掉有用内容。"""
    item = message(1, "嗯")
    await _seed_messages(factory, item)
    embedding = KeywordEmbedding()
    recall = SqlEpisodicRecall(factory, embedding=embedding)

    written = await recall.index(tenant_id=TENANT, conversation_id=CONVERSATION, messages=(item,))

    assert written == 0
    assert embedding.calls == []


async def test_index_without_provider_is_a_noop(factory) -> None:  # type: ignore[no-untyped-def]
    item = message(1, "我最近在学摄影")
    await _seed_messages(factory, item)
    recall = SqlEpisodicRecall(factory, embedding=None)

    assert await recall.index(tenant_id=TENANT, conversation_id=CONVERSATION, messages=(item,)) == 0
    assert await recall.recall(tenant_id=TENANT, conversation_id=CONVERSATION, query="摄影") == ()


# ------------------------------------------------------------------- 召回


async def test_recall_returns_nearest_message_first(factory) -> None:  # type: ignore[no-untyped-def]
    """余弦距离排序必须真的生效——这是整条链路唯一无法在单元测试里验证的部分。"""
    items = (
        message(1, "我最近在学摄影", seconds=0),
        message(2, "周末去跑步了", seconds=60),
        message(3, "今天做饭失败", seconds=120),
    )
    await _seed_messages(factory, *items)
    recall = SqlEpisodicRecall(factory, embedding=KeywordEmbedding())
    await recall.index(tenant_id=TENANT, conversation_id=CONVERSATION, messages=items)

    hits = await recall.recall(
        tenant_id=TENANT, conversation_id=CONVERSATION, query="你还在摄影吗", limit=1
    )

    assert [hit.message_id for hit in hits] == ["conv-recall:1"]
    assert hits[0].score > 0.99
    assert hits[0].text == "我最近在学摄影"


async def test_cross_session_recall_filters_instance_channel_and_tenant(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    sources = (
        ("recall-local-group", TENANT, "wechat_desktop", "wx-1", "最近在学摄影和跑步"),
        ("recall-other-instance", TENANT, "wechat_desktop", "wx-2", "我最近在学摄影"),
        ("recall-other-channel", TENANT, "wechat_kf", "wx-1", "我最近在学摄影"),
        ("recall-other-tenant", "recall-foreign", "wechat_desktop", "wx-1", "我最近在学摄影"),
    )
    recall = SqlEpisodicRecall(factory, embedding=KeywordEmbedding())
    try:
        for conversation, tenant, channel, instance, body in sources:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "INSERT INTO conversations (conversation_id, tenant_id, channel_type, "
                        "channel_instance_id, kind, title) "
                        "VALUES (:c, :t, :channel, :instance, 'group', :c)"
                    ),
                    {"c": conversation, "t": tenant, "channel": channel, "instance": instance},
                )
            item = message(1, body, conversation_id=conversation)
            await _seed_messages(factory, item, conversation_id=conversation)
            assert (
                await recall.index(tenant_id=tenant, conversation_id=conversation, messages=(item,))
                == 1
            )

        hits = await recall.recall_across(
            tenant_id=TENANT,
            conversation_id=CONVERSATION,
            query="你还在摄影吗",
            sender="wxid_friend",
            limit=1,
        )
        assert [hit.message_id for hit in hits] == ["recall-local-group:1"]
    finally:
        async with factory.begin() as session:
            for conversation, *_ in sources:
                await session.execute(
                    text("DELETE FROM embeddings WHERE object_id = :m"),
                    {"m": f"{conversation}:1"},
                )
                await session.execute(
                    text("DELETE FROM messages WHERE conversation_id = :c"), {"c": conversation}
                )
                await session.execute(
                    text("DELETE FROM conversations WHERE conversation_id = :c"),
                    {"c": conversation},
                )


async def test_blocked_learning_survives_replay_and_disables_existing_recall(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    items = (
        message(1, "我最近在学摄影"),
        message(2, "我最近在学摄影和跑步"),
        message(3, "周末一起去跑步"),
    )
    await _seed_messages(factory, *items)
    recall = SqlEpisodicRecall(factory, embedding=KeywordEmbedding())
    assert await recall.index(tenant_id=TENANT, conversation_id=CONVERSATION, messages=items[:1])
    await SqlMemoryLearningPolicyStore(factory).block(
        conversation_id=CONVERSATION, message_ids=tuple(row.message_id for row in items[:2])
    )
    assert await SqlMemoryLearningPolicyStore(factory).blocked(
        conversation_id=CONVERSATION, message_ids=tuple(row.message_id for row in items)
    ) == frozenset(row.message_id for row in items[:2])
    assert await recall.index(tenant_id=TENANT, conversation_id=CONVERSATION, messages=items) == 1
    hits = await recall.recall(tenant_id=TENANT, conversation_id=CONVERSATION, query="摄影")
    assert all(hit.message_id not in {row.message_id for row in items[:2]} for hit in hits)


async def test_recall_excludes_recent_window(factory) -> None:  # type: ignore[no-untyped-def]
    """最近窗口里已经出现过的消息不能再出现在召回段，否则同一句话会重复两次。"""
    items = (
        message(1, "我最近在学摄影", seconds=0),
        message(2, "摄影要买什么镜头", seconds=60),
    )
    await _seed_messages(factory, *items)
    recall = SqlEpisodicRecall(factory, embedding=KeywordEmbedding())
    await recall.index(tenant_id=TENANT, conversation_id=CONVERSATION, messages=items)

    hits = await recall.recall(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        query="摄影用什么镜头",
        exclude_message_ids=("conv-recall:2",),
        limit=5,
    )

    assert [hit.message_id for hit in hits] == ["conv-recall:1"]


async def test_recall_is_scoped_to_conversation(factory) -> None:  # type: ignore[no-untyped-def]
    """别的会话的消息绝不能被召回——这是权限边界，不是相关性偏好。"""
    items = (message(1, "我最近在学摄影"),)
    await _seed_messages(factory, *items)
    recall = SqlEpisodicRecall(factory, embedding=KeywordEmbedding())
    await recall.index(tenant_id=TENANT, conversation_id=CONVERSATION, messages=items)

    hits = await recall.recall(tenant_id=TENANT, conversation_id="另一个会话", query="摄影")

    assert hits == ()


async def test_group_recall_can_be_scoped_to_specific_speakers(factory) -> None:  # type: ignore[no-untyped-def]
    """群里回答 A 时不能召回 B 说过的话。

    不收窄的话，B 的消息会进证据池被当成"A 的陈述"的依据，既让核验误判通过，
    也会让模型把 B 的情况安到 A 头上。
    """
    alice = message(1, "我最近在学摄影", seconds=0, sender="wxid_alice")
    bob = message(2, "我在成都做建筑设计", seconds=60, sender="wxid_bob")
    await _seed_messages(factory, alice, bob)
    recall = SqlEpisodicRecall(factory, embedding=KeywordEmbedding())
    await recall.index(tenant_id=TENANT, conversation_id=CONVERSATION, messages=(alice, bob))

    to_alice = await recall.recall(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        query="我在哪工作",
        senders=("wxid_alice",),
        limit=5,
    )

    assert [hit.message_id for hit in to_alice] == ["conv-recall:1"]
    assert all(hit.sender_channel_user_id == "wxid_alice" for hit in to_alice)

    both = await recall.recall(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        query="我在哪工作",
        senders=("wxid_alice", "wxid_bob"),
        limit=5,
    )
    assert {hit.sender_channel_user_id for hit in both} == {"wxid_alice", "wxid_bob"}


async def test_reranker_decides_final_order(factory) -> None:  # type: ignore[no-untyped-def]
    items = (
        message(1, "我最近在学摄影", seconds=0),
        message(2, "周末去跑步了", seconds=60),
    )
    await _seed_messages(factory, *items)
    embedding = KeywordEmbedding()
    reranker = FixedReranker(("conv-recall:2", "conv-recall:1"))
    recall = SqlEpisodicRecall(factory, embedding=embedding, reranker=reranker)
    await recall.index(tenant_id=TENANT, conversation_id=CONVERSATION, messages=items)

    hits = await recall.recall(
        tenant_id=TENANT, conversation_id=CONVERSATION, query="摄影", limit=2
    )

    assert reranker.calls == 1
    assert [hit.message_id for hit in hits] == ["conv-recall:2", "conv-recall:1"]


async def test_rerank_failure_falls_back_to_vector_order(factory) -> None:  # type: ignore[no-untyped-def]
    """rerank 只改善排序，它挂了不该让整次召回失败。"""
    items = (message(1, "我最近在学摄影", seconds=0),)
    await _seed_messages(factory, *items)
    recall = SqlEpisodicRecall(
        factory, embedding=KeywordEmbedding(), reranker=FixedReranker((), fail=True)
    )
    await recall.index(tenant_id=TENANT, conversation_id=CONVERSATION, messages=items)

    hits = await recall.recall(tenant_id=TENANT, conversation_id=CONVERSATION, query="摄影")

    assert [hit.message_id for hit in hits] == ["conv-recall:1"]


async def test_embedding_failure_does_not_raise(factory) -> None:  # type: ignore[no-untyped-def]
    """嵌入服务挂了，召回返回空而不是抛错——召回是增强项。"""

    class Broken:
        @property
        def model_id(self) -> str:
            return "broken"

        @property
        def model_revision(self) -> str:
            return "r"

        @property
        def dimension(self) -> int:
            return DIMENSION

        async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
            raise EmbeddingCallError("额度不足", retryable=False, status=402)

    recall = SqlEpisodicRecall(factory, embedding=Broken())

    assert await recall.recall(tenant_id=TENANT, conversation_id=CONVERSATION, query="摄影") == ()


# ---------------------------------------------------------------- 渲染


def test_render_recalled_labels_speaker_and_orders_by_relevance() -> None:
    """顺序必须按相关性，不能按时间——否则 rerank 的第一名会被排到最后，
    检索做的功全扔了。时间靠每行的时间戳传达，不靠行的先后。
    """
    from nexus.modules.conversation.application.ports import RecalledMessage

    rendered = render_recalled(
        (
            RecalledMessage(
                message_id="m2",
                sender_channel_user_id="wxid_agent",
                occurred_at=NOW + timedelta(minutes=5),
                text="我记得你说过在学摄影",
                score=0.2,
            ),
            RecalledMessage(
                message_id="m1",
                sender_channel_user_id="wxid_friend",
                occurred_at=NOW,
                text="我最近在学摄影",
                score=0.9,
            ),
        ),
        agent_id="wxid_agent",
    )

    lines = rendered.splitlines()
    assert "更早的对话" in lines[0]
    # score 高的在前，即使它更早
    assert "对方: 我最近在学摄影" in lines[1]
    assert "我: 我记得你说过在学摄影" in lines[2]
    # 时间戳要带上，否则模型分不清"三天前"和"三分钟前"
    assert lines[1].startswith(NOW.strftime("%m-%d %H:%M"))
    assert lines[2].startswith((NOW + timedelta(minutes=5)).strftime("%m-%d %H:%M"))


def test_render_recalled_is_empty_without_hits() -> None:
    assert render_recalled((), agent_id="wxid_agent") == ""
