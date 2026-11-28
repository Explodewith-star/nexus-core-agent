"""Real PostgreSQL source, privacy, expiry and deletion checks; disposable database only."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.bootstrap.observability import ObservabilityService
from nexus.modules.conversation.application.episode_memory import EpisodeMemory
from nexus.modules.conversation.application.evidence import verify_claims
from nexus.modules.conversation.application.ports import (
    HistoryCursor,
    HistoryMessage,
    PendingMessage,
)
from nexus.modules.conversation.domain.episode import Episode, EpisodeCategory, EpisodeVisibility
from nexus.modules.conversation.domain.output_policy import Claim, ClaimVerification
from nexus.modules.conversation.domain.value_objects import ConversationKind
from nexus.modules.conversation.infrastructure.episode_memory import SqlEpisodeStore
from nexus.modules.conversation.infrastructure.models import (
    ConversationRow,
    EpisodeRow,
    EpisodeSourceBlockRow,
    EpisodeUsageRow,
    MessageRow,
)
from nexus.modules.conversation.infrastructure.recall import SqlEpisodicRecall
from nexus.modules.conversation.infrastructure.repositories import (
    SqlConversationHistoryQuery,
    SqlEvidenceRepository,
)
from nexus.shared.application.embedding import (
    EmbeddingCallError,
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingUsage,
)
from nexus.shared.application.llm import LlmRequest, LlmResponse, LlmUsage
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration
# The observability query measures a rolling seven-day window against wall time.
NOW = datetime.now(UTC).replace(microsecond=0)
TENANT = "episode-integration"


@pytest.fixture
async def factory():  # type: ignore[no-untyped-def]
    url = get_settings().database_url
    if not str(make_url(url).database).startswith("nexus_episode_verify_"):
        pytest.skip(
            "Episode integration tests require a disposable nexus_episode_verify_* database"
        )
    engine = create_engine(url)
    session_factory = create_session_factory(engine)
    async with session_factory() as session:
        await session.execute(text("DELETE FROM embeddings WHERE tenant_id=:t"), {"t": TENANT})
        await session.execute(delete(EpisodeUsageRow).where(EpisodeUsageRow.tenant_id == TENANT))
        await session.execute(delete(ConversationRow).where(ConversationRow.tenant_id == TENANT))
        await session.commit()
        for conversation_id, kind, instance in [
            ("ep-direct", "direct", "i1"),
            ("ep-group", "group", "i1"),
            ("ep-direct2", "direct", "i1"),
            ("ep-other-instance", "group", "i2"),
        ]:
            session.add(
                ConversationRow(
                    conversation_id=conversation_id,
                    tenant_id=TENANT,
                    channel_type="wechat",
                    channel_instance_id=instance,
                    kind=kind,
                )
            )
        await session.commit()
    try:
        yield session_factory
    finally:
        async with session_factory() as session:
            await session.execute(text("DELETE FROM embeddings WHERE tenant_id=:t"), {"t": TENANT})
            await session.execute(
                delete(EpisodeUsageRow).where(EpisodeUsageRow.tenant_id == TENANT)
            )
            await session.execute(
                delete(ConversationRow).where(ConversationRow.tenant_id == TENANT)
            )
            await session.commit()
        await engine.dispose()


async def seed(
    factory: async_sessionmaker[AsyncSession],
    *,
    message_id: str = "ep-m1",
    body: str = "今晚吃火锅",
    sender: str = "u1",
    at: datetime = NOW,
    sequence: int = 2,
) -> PendingMessage:
    content = {"parts": [{"type": "text", "text": body}]}
    async with factory() as session:
        session.add(
            MessageRow(
                message_id=message_id,
                conversation_id="ep-direct",
                sender_channel_user_id=sender,
                content=content,
                occurred_at=at,
                channel_sequence=sequence,
            )
        )
        await session.commit()
    return PendingMessage(
        message_id=message_id,
        tenant_id=TENANT,
        workspace_id=None,
        conversation_id="ep-direct",
        channel_type="wechat",
        channel_instance_id="i1",
        conversation_kind=ConversationKind.DIRECT,
        sender_channel_user_id=sender,
        content=content,
        occurred_at=at,
        channel_sequence=sequence,
    )


def episode(item: PendingMessage, *, private: bool = False, key: str = "ep-1") -> Episode:
    parts = item.content["parts"]
    return Episode(
        episode_id=key,
        tenant_id=TENANT,
        channel_type="wechat",
        channel_instance_id="i1",
        subject_identity_id="identity:u1",
        subject_channel_user_id="u1",
        conversation_id="ep-direct",
        source_message_id=item.message_id,
        context_message_id=None,
        category=EpisodeCategory.MEAL,
        quote=str(parts[0]["text"]),
        context_quote="",
        event_date=NOW.date(),
        occurred_at=item.occurred_at,
        last_confirmed_at=item.occurred_at,
        confirmations=1,
        visibility=EpisodeVisibility.PRIVATE if private else EpisodeVisibility.PUBLIC,
    )


def request(
    *, requester: str = "u1", direct: bool = False, at: datetime = NOW + timedelta(minutes=1)
) -> PendingMessage:
    return PendingMessage(
        message_id="ep-request",
        tenant_id=TENANT,
        workspace_id=None,
        conversation_id="ep-direct2" if direct else "ep-group",
        channel_type="wechat",
        channel_instance_id="i1",
        conversation_kind=ConversationKind.DIRECT if direct else ConversationKind.GROUP,
        sender_channel_user_id=requester,
        occurred_at=at,
        channel_sequence=10,
        content={
            "parts": [{"type": "text", "text": "晚饭吃什么"}],
            "mentions": [{"kind": "user", "channel_user_id": "u1"}],
        },
    )


class Identity:
    async def resolve(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
    ) -> str:
        return "identity:" + channel_user_id


class Classifier:
    async def complete(self, request: LlmRequest) -> LlmResponse:
        return LlmResponse(
            text='{"remember":true,"category":"meal","quote":"火锅","days_ago":0,"public":true}',
            model="deepseek-flash",
            usage=LlmUsage(input_tokens=100, output_tokens=40),
        )


class Embedding:
    model_id = "test-episode-embedding"
    model_revision = "r1"
    dimension = 1024

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        self.calls += 1
        if self.fail:
            raise EmbeddingCallError("synthetic outage", retryable=True)
        return EmbeddingResponse(
            vectors=tuple((1.0, *([0.0] * 1023)) for _ in request.inputs),
            model_id=self.model_id,
            model_revision=self.model_revision,
            dimension=self.dimension,
            usage=EmbeddingUsage(input_tokens=1),
        )


def service(store: SqlEpisodeStore) -> EpisodeMemory:
    return EpisodeMemory(
        store=store,
        identity=Identity(),
        llm=Classifier(),
        model="deepseek-flash",
        agent_channel_user_id="agent",
    )


async def test_short_answer_roundtrip_group_recall_and_evidence(factory):  # type: ignore[no-untyped-def]
    question = await seed(
        factory,
        message_id="ep-q1",
        body="晚上吃什么？",
        sender="agent",
        at=NOW - timedelta(seconds=1),
        sequence=1,
    )
    answer = await seed(factory, body="火锅")
    store = SqlEpisodeStore(factory, agent_channel_user_id="agent")
    memory = service(store)
    await memory.observe(
        answer,
        history=[
            HistoryMessage(
                message_id=question.message_id,
                sender_channel_user_id="agent",
                occurred_at=question.occurred_at,
                content=question.content,
            )
        ],
        now=NOW,
    )
    recalled = await memory.recall(request(), now=NOW + timedelta(minutes=1))
    assert "火锅" in recalled.text
    assert recalled.evidence
    ref = recalled.evidence[0].ref
    claim = Claim(
        claim_id="c1",
        text="你晚上吃火锅",
        verification=ClaimVerification.SUPPORTED,
        evidence_refs=(ref,),
    )
    async with factory() as session:
        outcome = await verify_claims(
            [claim],
            repository=SqlEvidenceRepository(session),
            conversation_id="ep-group",
            requester="u1",
            at=NOW + timedelta(minutes=1),
            trusted_refs=[ref],
        )
        assert not outcome.any_downgraded
        row = await session.scalar(
            select(EpisodeUsageRow).where(EpisodeUsageRow.tenant_id == TENANT)
        )
        assert row is not None and row.cost_micro_usd > 0
        cost = row.cost_micro_usd
    observation = ObservabilityService(factory)
    stats = await observation.stats(tenant_id=TENANT, days=7)
    assert stats["window_cost_micro_usd"] == cost
    assert stats["episode_extraction"]["calls"] == 1
    assert stats["memory"]["active_episodes"] == 1
    trace = await observation.trace(message_id=answer.message_id)
    assert trace["episode_memory"]["classification_cost_micro_usd"] == cost
    assert len(trace["episode_memory"]["records"]) == 1


async def test_embedding_outage_does_not_break_lexical_recall(factory):  # type: ignore[no-untyped-def]
    item = await seed(factory)
    store = SqlEpisodeStore(factory, embedding=Embedding(fail=True))
    await store.save(episode(item), now=NOW)
    result = await service(store).recall(request(), now=NOW + timedelta(minutes=1))
    assert "火锅" in result.text


async def test_private_context_and_send_time_authorization(factory):  # type: ignore[no-untyped-def]
    item = await seed(factory)
    store = SqlEpisodeStore(factory)
    await store.save(episode(item), now=NOW)
    secret = await seed(
        factory, message_id="ep-secret", body="别告诉别人", at=NOW + timedelta(seconds=2)
    )
    await store.privatize(item=secret)
    assert not (await service(store).recall(request(), now=NOW + timedelta(minutes=1))).evidence
    assert (
        await service(store).recall(request(direct=True), now=NOW + timedelta(minutes=1))
    ).evidence
    assert not (
        await service(store).recall(
            request(requester="u2", direct=True), now=NOW + timedelta(minutes=1)
        )
    ).evidence
    async with factory() as session:
        claim = Claim(
            claim_id="c1",
            text="你晚上吃火锅",
            verification=ClaimVerification.SUPPORTED,
            evidence_refs=("episode:ep-1",),
        )
        outcome = await verify_claims(
            [claim],
            repository=SqlEvidenceRepository(session),
            conversation_id="ep-group",
            requester="u1",
            at=NOW + timedelta(minutes=1),
            trusted_refs=["episode:ep-1"],
        )
        assert outcome.any_downgraded
    future = await seed(factory, message_id="ep-m2", at=NOW + timedelta(minutes=2))
    await store.save(episode(future, key="ep-2"), now=future.occurred_at)
    async with factory() as session:
        row = await session.get(EpisodeRow, "ep-2")
        assert row is not None and row.visibility == "private"


async def test_reinforcement_is_idempotent_and_does_not_reembed(factory):  # type: ignore[no-untyped-def]
    item = await seed(factory)
    embedding = Embedding()
    store = SqlEpisodeStore(factory, embedding=embedding)
    await store.save(episode(item), now=NOW)
    await store.save(episode(item), now=NOW)
    other = await seed(factory, message_id="ep-repeat", at=NOW + timedelta(minutes=2))
    await store.save(episode(other), now=other.occurred_at)
    async with factory() as session:
        row = await session.get(EpisodeRow, "ep-1")
        assert row is not None and row.confirmations == 2
        assert row.last_confirmed_at == other.occurred_at
    assert embedding.calls == 1


async def test_expiry_removes_vectors_and_cannot_reindex_old_source(factory):  # type: ignore[no-untyped-def]
    item = await seed(factory)
    store = SqlEpisodeStore(factory, embedding=Embedding(), agent_channel_user_id="agent")
    await store.save(episode(item), now=NOW)
    assert (
        await store.cleanup(
            tenant_id=TENANT, channel_instance_id="i1", now=NOW + timedelta(days=31)
        )
        == 1
    )
    await store.save(episode(item), now=NOW + timedelta(days=31))
    async with factory() as session:
        assert await session.get(EpisodeRow, "ep-1") is None
        block = await session.get(EpisodeSourceBlockRow, item.message_id)
        assert block is not None and block.reason_code == "expired"
        assert not await session.scalar(
            text("SELECT 1 FROM embeddings WHERE tenant_id=:t"), {"t": TENANT}
        )
    assert (
        await SqlEpisodicRecall(factory, embedding=Embedding()).index(
            tenant_id=TENANT,
            conversation_id="ep-direct",
            messages=[
                HistoryMessage(
                    message_id=item.message_id,
                    sender_channel_user_id="u1",
                    occurred_at=NOW,
                    content=item.content,
                )
            ],
        )
        == 0
    )


async def test_explicit_forget_is_tenant_scoped_and_cannot_revive_private_source(factory):  # type: ignore[no-untyped-def]
    item = await seed(factory)
    store = SqlEpisodeStore(factory, agent_channel_user_id="agent")
    await store.save(episode(item, private=True), now=NOW)
    assert (
        await store.forget(
            tenant_id="other-tenant", subject_identity_id="identity:u1", predicates=()
        )
        == 0
    )
    assert (
        await store.forget(
            tenant_id=TENANT, subject_identity_id="identity:u1", predicates=("city",)
        )
        == 0
    )
    assert (
        await store.forget(
            tenant_id=TENANT, subject_identity_id="identity:u1", predicates=("episode",)
        )
        == 1
    )
    await store.save(episode(item, private=True), now=NOW)
    async with factory() as session:
        assert await session.get(EpisodeRow, "ep-1") is None
        block = await session.get(EpisodeSourceBlockRow, item.message_id)
        assert block is not None and block.reason_code == "forgotten"


async def test_forged_sources_and_unknown_episode_refs_fail_closed(factory):  # type: ignore[no-untyped-def]
    item = await seed(factory)
    store = SqlEpisodeStore(factory)
    with pytest.raises(InvalidValueError):
        await store.save(replace(episode(item), subject_channel_user_id="u2"), now=NOW)
    with pytest.raises(InvalidValueError):
        await store.save(replace(episode(item), quote="不存在的原话"), now=NOW)
    await store.save(episode(item), now=NOW)
    async with factory() as session:
        for ref in ["episode:ep-1", "episode:nonexistent", "msg:ep-m1"]:
            claim = Claim(
                claim_id="c1",
                text="你晚上吃火锅",
                verification=ClaimVerification.SUPPORTED,
                evidence_refs=(ref,),
            )
            outcome = await verify_claims(
                [claim],
                repository=SqlEvidenceRepository(session),
                conversation_id="ep-group",
                requester="u1",
                at=NOW + timedelta(minutes=1),
                trusted_refs=[] if ref == "episode:ep-1" else [ref],
            )
            assert outcome.any_downgraded


async def test_no_cross_instance_person_or_future_recall(factory):  # type: ignore[no-untyped-def]
    item = await seed(factory)
    store = SqlEpisodeStore(factory)
    await store.save(episode(item), now=NOW)
    for query in [
        replace(request(), tenant_id="other"),
        replace(request(), channel_instance_id="i2", conversation_id="ep-other-instance"),
        replace(request(), occurred_at=NOW - timedelta(seconds=1)),
        replace(
            request(requester="u2"), content={"parts": [{"type": "text", "text": "晚饭吃什么"}]}
        ),
    ]:
        assert not (await service(store).recall(query, now=NOW + timedelta(minutes=1))).evidence


async def test_same_second_order_is_the_full_message_tuple(factory):  # type: ignore[no-untyped-def]
    item = await seed(factory, sequence=2)
    store = SqlEpisodeStore(factory)
    await store.save(episode(item), now=NOW)
    later = request(at=NOW)
    assert (await service(store).recall(later, now=NOW)).evidence
    earlier = replace(later, channel_sequence=1)
    assert not (await service(store).recall(earlier, now=NOW)).evidence


async def test_forget_also_hides_derived_agent_reply_from_history(factory):  # type: ignore[no-untyped-def]
    item = await seed(factory)
    await seed(
        factory,
        message_id="ep-agent-reply",
        sender="agent",
        body="火锅好吃呀",
        at=NOW + timedelta(seconds=1),
        sequence=3,
    )
    store = SqlEpisodeStore(factory, agent_channel_user_id="agent")
    await store.save(episode(item), now=NOW)
    assert (
        await store.forget(tenant_id=TENANT, subject_identity_id="identity:u1", predicates=()) == 1
    )
    history = await SqlConversationHistoryQuery(factory).recent_messages(
        conversation_id="ep-direct",
        cursor=HistoryCursor(
            occurred_at=NOW + timedelta(minutes=1), channel_sequence=10, message_id="next"
        ),
        limit=10,
    )
    assert history == []


async def test_privacy_release_does_not_publish_past_secrets(factory):  # type: ignore[no-untyped-def]
    item = await seed(factory)
    store = SqlEpisodeStore(factory, agent_channel_user_id="agent")
    await store.save(episode(item, private=True), now=NOW)
    secret = await seed(
        factory, message_id="ep-secret", body="别告诉别人", at=NOW + timedelta(seconds=1)
    )
    await store.privatize(item=secret)
    release = await seed(
        factory, message_id="ep-release", body="解除保密", at=NOW + timedelta(seconds=2)
    )
    with pytest.raises(InvalidValueError):
        await store.release(item=replace(release, sender_channel_user_id="u2"))
    assert await store.private_context(item=release)
    await store.release(item=release)
    assert not await store.private_context(item=release)
    future = await seed(
        factory, message_id="ep-future", body="今晚吃面条", at=NOW + timedelta(seconds=3)
    )
    await store.save(episode(future, key="ep-future-event"), now=future.occurred_at)
    async with factory() as session:
        old = await session.get(EpisodeRow, "ep-1")
        new = await session.get(EpisodeRow, "ep-future-event")
        assert old is not None and old.visibility == "private"
        assert new is not None and new.visibility == "public"
