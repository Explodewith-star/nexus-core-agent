"""遗忘的真实数据库验收：删干净了没有？

单测能证明"调用了哪些方法"，证明不了**真删干净了**。这里要证的正是后者：

* ``fact_records`` / ``memory_candidates`` 的行真的消失（含 SUPERSEDED 历史）；
* ``embeddings`` 里那些**包含被遗忘值**的消息向量也消失了——这是最容易漏
  的一步，漏了就等于"用户说忘掉，语义检索还能召回"；
* ``forget_requests`` 保留完整执行记录，``audit_log`` 有留痕但不含被删内容。

运行：

    uv run pytest -m integration tests/integration/test_forget_execution.py
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.ports import HistoryMessage
from nexus.modules.conversation.infrastructure.recall import SqlEpisodicRecall
from nexus.modules.knowledge.application.forget import ForgetExecutor
from nexus.modules.knowledge.domain.forget import ForgetRequest, ForgetTarget
from nexus.modules.knowledge.infrastructure.repositories import (
    SqlForgetRequestLog,
    SqlForgetStore,
)
from nexus.shared.application.embedding import EmbeddingRequest, EmbeddingResponse, EmbeddingUsage
from nexus.shared.infra.audit import SqlAuditTrail
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 31, 23, 0, tzinfo=UTC)
TENANT = "t1"
IDENTITY = "idn_forget_test"
CONVERSATION = "conv-forget"
DIMENSION = 1024


class StubEmbedding:
    """只为让索引跑起来的假嵌入。召回正确性另有测试，这里只关心"行在不在"。"""

    @property
    def model_id(self) -> str:
        return "stub-embed"

    @property
    def model_revision(self) -> str:
        return "rev-1"

    @property
    def dimension(self) -> int:
        return DIMENSION

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        return EmbeddingResponse(
            vectors=tuple((1.0, *(0.0 for _ in range(DIMENSION - 1))) for _ in request.inputs),
            model_id=self.model_id,
            model_revision=self.model_revision,
            dimension=DIMENSION,
            usage=EmbeddingUsage(input_tokens=len(request.inputs)),
        )


class FixedClock:
    def now(self) -> datetime:
        return NOW


async def _identity_lookup(tenant_id: str, identity_id: str) -> tuple[str, str, str] | None:
    if tenant_id != TENANT or identity_id != IDENTITY:
        return None
    return ("wechat_desktop", "wx-forget", "wxid_x")


@pytest.fixture
async def factory():  # type: ignore[no-untyped-def]
    engine = create_engine(get_settings().database_url)
    session_factory = create_session_factory(engine)
    try:
        await _cleanup(session_factory)
        yield session_factory
        await _cleanup(session_factory)
    finally:
        await engine.dispose()


async def _cleanup(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """测试隔离专用。

    ``forget_requests`` 与 ``audit_log`` 在生产里**永不删除**（数据库层对应用
    角色 ``REVOKE DELETE``）。这里清掉只是为了同一套断言能反复跑——测试用的是
    表所有者连接，所以删得动。别把这段当成"可以给业务代码开放删除"。
    """
    async with session_factory() as session:
        await session.execute(text("DELETE FROM embeddings WHERE tenant_id = :t"), {"t": TENANT})
        await session.execute(
            text("DELETE FROM memory_candidates WHERE subject_identity_id = :i"), {"i": IDENTITY}
        )
        await session.execute(
            text("DELETE FROM fact_records WHERE subject_identity_id = :i"), {"i": IDENTITY}
        )
        await session.execute(
            text("DELETE FROM forget_requests WHERE subject_identity_id = :i"), {"i": IDENTITY}
        )
        await session.execute(
            text("DELETE FROM channel_identities WHERE identity_id = :i"), {"i": IDENTITY}
        )
        await session.commit()
        await session.execute(text("DELETE FROM audit_log WHERE target_id = :i"), {"i": IDENTITY})
        await session.execute(
            text("DELETE FROM messages WHERE conversation_id = :c"), {"c": CONVERSATION}
        )
        await session.execute(
            text("DELETE FROM conversations WHERE conversation_id = :c"), {"c": CONVERSATION}
        )
        await session.commit()


async def _seed(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        await session.execute(
            text(
                # 实例 id 必须与真实数据错开：``uq_channel_identities_external`` 是
                # (tenant, instance, user) 唯一，而开发机上有一条真实平台写入的
                # ('t1', 'wx-1', 'wxid_x')。用 ``ON CONFLICT DO NOTHING`` 时那条冲突
                # 会让本次插入被**静默跳过**，随后 fact_records 直接 FK 失败——
                # 症状是"单独跑全过、真机上跑过之后再跑就红"。
                "INSERT INTO channel_identities (identity_id, tenant_id, channel_type, "
                "channel_instance_id, channel_user_id, display_name, first_seen_at, last_seen_at) "
                "VALUES (:i, :t, 'wechat_desktop', 'wx-forget', 'wxid_x', '小鱼', :n, :n) "
                "ON CONFLICT DO NOTHING"
            ),
            {"i": IDENTITY, "t": TENANT, "n": NOW},
        )
        # 一条 ACTIVE + 一条 SUPERSEDED 历史：历史也必须消失。
        # 注意 ck_fact_superseded_complete：superseded 行必须有 valid_to 与
        # superseded_by_id，缺一个就是"被取代了但不知道被谁取代"。
        await session.execute(
            text(
                "INSERT INTO fact_records (fact_id, tenant_id, subject_identity_id, predicate, "
                "value, status, valid_from, valid_to, source_candidate_id, sensitivity, "
                "confidence) VALUES "
                "('fact_city_new', :t, :i, 'city', '杭州', 'active', :now, NULL, 'c2', "
                "'internal', 1.0)"
            ),
            {"t": TENANT, "i": IDENTITY, "now": NOW},
        )
        await session.execute(
            text(
                "INSERT INTO fact_records (fact_id, tenant_id, subject_identity_id, predicate, "
                "value, status, valid_from, valid_to, superseded_by_id, source_candidate_id, "
                "sensitivity, confidence) VALUES "
                "('fact_city_old', :t, :i, 'city', '成都', 'superseded', :old, :now, "
                "'fact_city_new', 'c1', 'internal', 1.0)"
            ),
            {"t": TENANT, "i": IDENTITY, "now": NOW, "old": NOW - timedelta(days=3)},
        )
        await session.execute(
            text(
                "INSERT INTO fact_records (fact_id, tenant_id, subject_identity_id, predicate, "
                "value, status, valid_from, source_candidate_id, sensitivity, confidence) "
                "VALUES ('fact_interest', :t, :i, 'interest', '摄影', 'active', :now, 'c3', "
                "'internal', 1.0)"
            ),
            {"t": TENANT, "i": IDENTITY, "now": NOW},
        )
        await session.execute(
            text(
                "INSERT INTO memory_candidates (candidate_id, tenant_id, subject_identity_id, "
                "predicate, value, source_kind, trust_level, occurred_at, validation_status) "
                "VALUES ('cand1', :t, :i, 'city', '杭州', 'message', 2, :now, 'accepted')"
            ),
            {"t": TENANT, "i": IDENTITY, "now": NOW},
        )

        await session.execute(
            text(
                "INSERT INTO conversations (conversation_id, tenant_id, channel_type, "
                "channel_instance_id, kind, title) VALUES (:c, :t, 'wechat_desktop', "
                "'wx-forget', 'direct', '测试')"
            ),
            {"c": CONVERSATION, "t": TENANT},
        )
        bodies = ["我搬到杭州了，之前一直住成都", "今天天气不错", "周末在学摄影"]
        for index, body in enumerate(bodies):
            await session.execute(
                text(
                    "INSERT INTO messages (message_id, conversation_id, channel_sequence, "
                    "sender_channel_user_id, content, occurred_at) "
                    "VALUES (:m, :c, :s, 'wxid_x', CAST(:body AS jsonb), :o)"
                ),
                {
                    "m": f"{CONVERSATION}:{index + 1}",
                    "c": CONVERSATION,
                    "s": index + 1,
                    "body": json.dumps(
                        {"parts": [{"type": "text", "text": body}]}, ensure_ascii=False
                    ),
                    "o": NOW + timedelta(seconds=index),
                },
            )
        await session.commit()


def _history(*texts: str) -> tuple[HistoryMessage, ...]:
    return tuple(
        HistoryMessage(
            message_id=f"{CONVERSATION}:{index + 1}",
            sender_channel_user_id="wxid_x",
            occurred_at=NOW + timedelta(seconds=index),
            content={"parts": [{"type": "text", "text": body}]},
        )
        for index, body in enumerate(texts)
    )


async def _count(
    session_factory: async_sessionmaker[AsyncSession], sql: str, **params: object
) -> int:
    async with session_factory() as session:
        return int((await session.execute(text(sql), params)).scalar_one())


def _executor(
    factory: async_sessionmaker[AsyncSession], recall: SqlEpisodicRecall
) -> ForgetExecutor:
    return ForgetExecutor(
        store=SqlForgetStore(factory, source_fence=SqlEpisodicRecall.fence_forgotten_sources),
        vectors=recall,
        requests=SqlForgetRequestLog(factory),
        audit=SqlAuditTrail(factory),
        clock=FixedClock(),
    )


async def test_interrupted_forget_reuses_the_committed_cleanup_plan(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed(factory)
    requests = SqlForgetRequestLog(factory, recover_interrupted=True)
    store = SqlForgetStore(factory, source_fence=SqlEpisodicRecall.fence_forgotten_sources)
    request = ForgetRequest(
        subject_identity_id=IDENTITY,
        predicates=("city", "commitment"),
        targets=frozenset(
            {
                ForgetTarget.STRUCTURED_FACT,
                ForgetTarget.FACT_HISTORY,
                ForgetTarget.PENDING_CANDIDATE,
                ForgetTarget.COMMITMENT,
            }
        ),
    )
    commitment_sql = text(
        "INSERT INTO commitment_records (commitment_id, tenant_id, conversation_id, "
        "created_by_identity_id, created_by_channel_user_id, debtor_label, creditor_label, "
        "obligation, source_message_id, source_quote, status, requested_at) VALUES "
        "(:id, :t, :c, :i, 'wxid_x', '我', '你', '示例事项', :src, '示例', 'open', :at)"
    )
    async with factory.begin() as session:
        await session.execute(
            commitment_sql,
            {
                "id": "before",
                "t": TENANT,
                "c": CONVERSATION,
                "i": IDENTITY,
                "src": f"{CONVERSATION}:1",
                "at": NOW,
            },
        )
    request_id = await requests.open(tenant_id=TENANT, request=request, requested_by=IDENTITY)
    async with requests.guard(request_id, TENANT) as acquired:
        assert acquired
        assert await requests.begin(request_id=request_id, tenant_id=TENANT) is not None
        before_interrupt = await store.delete_facts(
            tenant_id=TENANT,
            subject_identity_id=IDENTITY,
            predicates=request.predicates,
            request_id=request_id,
        )
        assert before_interrupt.fact_ids

    fresh_source = f"{CONVERSATION}:new"
    async with factory.begin() as session:
        await session.execute(
            text(
                "INSERT INTO messages (message_id, conversation_id, sender_channel_user_id, "
                "content, occurred_at) VALUES (:src, :c, 'wxid_x', '{}', :at)"
            ),
            {"src": fresh_source, "c": CONVERSATION, "at": NOW},
        )
        # Even a newly inserted candidate with an older event timestamp must survive.
        await session.execute(
            text(
                "INSERT INTO memory_candidates (candidate_id, tenant_id, subject_identity_id, "
                "predicate, value, source_kind, trust_level, occurred_at, validation_status, "
                "source_message_id) VALUES "
                "('late_candidate', :t, :i, 'city', '苏州', 'message', 2, :at, 'accepted', :src)"
            ),
            {"t": TENANT, "i": IDENTITY, "at": NOW - timedelta(days=1), "src": fresh_source},
        )
        await session.execute(
            text(
                "INSERT INTO fact_records (fact_id, tenant_id, subject_identity_id, predicate, "
                "value, status, valid_from, source_candidate_id, sensitivity, confidence) VALUES "
                "('late_fact', :t, :i, 'city', '苏州', 'active', :at, "
                "'late_candidate', 'internal', 1.0)"
            ),
            {"t": TENANT, "i": IDENTITY, "at": NOW},
        )
        await session.execute(
            commitment_sql,
            {
                "id": "after",
                "t": TENANT,
                "c": CONVERSATION,
                "i": IDENTITY,
                "src": fresh_source,
                "at": NOW,
            },
        )

    executor = ForgetExecutor(
        store=store,
        vectors=None,
        requests=requests,
        audit=SqlAuditTrail(factory),
        clock=FixedClock(),
        request_guard=requests.guard,
    )
    outcome = await executor.resume(request_id=request_id, tenant_id=TENANT)
    assert outcome is not None and outcome.status == "completed"
    assert outcome.deleted_facts == len(before_interrupt.fact_ids)
    assert outcome.deleted_candidates == outcome.deleted_commitments == 1
    assert await _count(factory, "SELECT count(*) FROM fact_records WHERE fact_id='late_fact'") == 1
    assert (
        await _count(
            factory, "SELECT count(*) FROM memory_candidates WHERE candidate_id='late_candidate'"
        )
        == 1
    )
    assert (
        await _count(factory, "SELECT count(*) FROM commitment_records WHERE commitment_id='after'")
        == 1
    )
    assert (
        await _count(
            factory,
            "SELECT count(*) FROM episode_source_blocks WHERE message_id=:src",
            src=fresh_source,
        )
        == 0
    )
    async with factory() as session:
        manifest = await session.scalar(
            text("SELECT fact_cleanup_plan FROM forget_requests WHERE request_id=:id"),
            {"id": request_id},
        )
    assert manifest == {
        "fact_ids": list(before_interrupt.fact_ids),
        "source_message_ids": list(before_interrupt.source_message_ids),
    }


async def test_forget_request_guard_excludes_a_concurrent_executor(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    requests = SqlForgetRequestLog(factory, recover_interrupted=True)
    request_id = await requests.open(
        tenant_id=TENANT,
        request=ForgetRequest(subject_identity_id=IDENTITY),
        requested_by=IDENTITY,
    )
    async with requests.guard(request_id, TENANT) as first:
        assert first
        async with requests.guard(request_id, TENANT) as second:
            assert not second
    async with requests.guard(request_id, TENANT) as recovered:
        assert recovered


async def test_forget_removes_facts_candidates_and_vectors(factory) -> None:  # type: ignore[no-untyped-def]
    await _seed(factory)
    embedding = StubEmbedding()
    recall = SqlEpisodicRecall(
        factory,
        embedding=embedding,
        identity_lookup=_identity_lookup,
        agent_channel_user_id="agent",
    )
    messages = _history("我搬到杭州了，之前一直住成都", "今天天气不错", "周末在学摄影")
    await recall.index(tenant_id=TENANT, conversation_id=CONVERSATION, messages=messages)
    assert (
        await _count(factory, "SELECT count(*) FROM embeddings WHERE tenant_id = :t", t=TENANT) == 3
    )

    outcome = await _executor(factory, recall).execute(
        ForgetRequest(subject_identity_id=IDENTITY, predicates=("city",)),
        tenant_id=TENANT,
        requested_by="wxid_user",
    )

    assert outcome.status == "completed"
    assert outcome.deleted_facts == 2, "ACTIVE + SUPERSEDED 历史都要删"
    assert outcome.deleted_candidates == 1
    # interest 不在谓词里，必须留着
    assert (
        await _count(
            factory,
            "SELECT count(*) FROM fact_records WHERE subject_identity_id = :i",
            i=IDENTITY,
        )
        == 1
    )
    assert (
        await _count(
            factory,
            "SELECT count(*) FROM memory_candidates WHERE subject_identity_id = :i",
            i=IDENTITY,
        )
        == 0
    )
    # 含"成都"的那条消息向量必须消失，不含的留着
    remaining = await _count(
        factory, "SELECT count(*) FROM embeddings WHERE tenant_id = :t", t=TENANT
    )
    assert remaining == 2
    hits = await recall.recall(
        tenant_id=TENANT, conversation_id=CONVERSATION, query="成都", limit=5
    )
    assert all("成都" not in hit.text for hit in hits), "遗忘后还能召回被删内容"


async def test_forget_records_request_and_audit_without_content(factory) -> None:  # type: ignore[no-untyped-def]
    await _seed(factory)
    recall = SqlEpisodicRecall(
        factory,
        embedding=StubEmbedding(),
        identity_lookup=_identity_lookup,
        agent_channel_user_id="agent",
    )

    await _executor(factory, recall).execute(
        ForgetRequest(subject_identity_id=IDENTITY), tenant_id=TENANT, requested_by="wxid_user"
    )

    async with factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT status, completed_at, completed_targets, targets "
                    "FROM forget_requests WHERE subject_identity_id = :i"
                ),
                {"i": IDENTITY},
            )
        ).one()
        audit = (
            await session.execute(
                text(
                    "SELECT action, outcome, detail FROM audit_log "
                    "WHERE target_id = :i AND action = 'memory_forgotten'"
                ),
                {"i": IDENTITY},
            )
        ).one()

    assert row[0] == "completed"
    assert row[1] is not None
    assert "vector_index" in row[2]
    assert "audit_note" not in row[3]
    assert audit[0] == "memory_forgotten"
    detail = audit[2]
    serialized = json.dumps(detail, ensure_ascii=False)
    assert "杭州" not in serialized and "摄影" not in serialized, "审计不能留被删的内容"
    assert detail["deleted_facts"] == 3


async def test_forget_is_idempotent(factory) -> None:  # type: ignore[no-untyped-def]
    """重跑安全：删除是幂等的，第二次删 0 行而不是报错。

    多存储之间没有分布式事务，崩溃后重跑是常态，不是异常。
    """
    await _seed(factory)
    recall = SqlEpisodicRecall(
        factory,
        embedding=StubEmbedding(),
        identity_lookup=_identity_lookup,
        agent_channel_user_id="agent",
    )
    executor = _executor(factory, recall)
    request = ForgetRequest(subject_identity_id=IDENTITY)

    first = await executor.execute(request, tenant_id=TENANT)
    second = await executor.execute(request, tenant_id=TENANT)

    assert first.deleted_facts == 3
    assert second.deleted_facts == 0
    assert second.status == "completed"


async def test_purging_vectors_requires_no_embedding_provider(factory) -> None:  # type: ignore[no-untyped-def]
    """清理不该依赖向量能力是否配置好——否则关掉召回就永远删不掉旧向量。"""
    await _seed(factory)
    writer = SqlEpisodicRecall(factory, embedding=StubEmbedding())
    await writer.index(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        messages=_history("我搬到杭州了，之前一直住成都", "今天天气不错"),
    )
    reader = SqlEpisodicRecall(
        factory, embedding=None, identity_lookup=_identity_lookup, agent_channel_user_id="agent"
    )

    outcome = await _executor(factory, reader).execute(
        ForgetRequest(subject_identity_id=IDENTITY, predicates=("city",)), tenant_id=TENANT
    )

    assert outcome.deleted_vectors == 1, "只有含被遗忘值的那条消息被清"
    assert (
        await _count(factory, "SELECT count(*) FROM embeddings WHERE tenant_id = :t", t=TENANT) == 1
    )


def test_purge_does_not_need_the_knowledge_protocol_import() -> None:
    """``SqlEpisodicRecall`` 靠结构对上 ``VectorPurger``，不 import 它——
    否则会话模块就依赖了知识模块的应用层，模块边界白划了。"""
    from nexus.modules.conversation.infrastructure.recall import SqlEpisodicRecall as Impl

    assert hasattr(Impl, "purge_objects")
    assert hasattr(Impl, "purge_containing_text")
