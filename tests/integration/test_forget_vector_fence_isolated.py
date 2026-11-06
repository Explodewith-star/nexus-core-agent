"""Forget and replay checks against an isolated pgvector database."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.core.container import DockerContainer
from testcontainers.core.waiting_utils import wait_for_logs

from nexus.bootstrap.container import _make_response_source_validity
from nexus.contracts.canonical_response import CanonicalResponse
from nexus.modules.conversation.application.ports import (
    HistoryCursor,
    HistoryMessage,
    PendingMessage,
)
from nexus.modules.conversation.domain.episode import Episode, EpisodeCategory, EpisodeVisibility
from nexus.modules.conversation.domain.evidence import EvidenceKind, EvidenceRef
from nexus.modules.conversation.domain.value_objects import ConversationKind
from nexus.modules.conversation.infrastructure.episode_memory import SqlEpisodeStore
from nexus.modules.conversation.infrastructure.models import (
    ConversationRow,
    EpisodeRow,
    EpisodeSourceBlockRow,
    EpisodeSourceRow,
    MessageRow,
    SocialDeliveryRow,
    SocialDeliverySourceRow,
)
from nexus.modules.conversation.infrastructure.recall import SqlEpisodicRecall
from nexus.modules.conversation.infrastructure.repositories import (
    SqlConversationHistoryQuery,
    SqlEvidenceRepository,
)
from nexus.modules.identity.infrastructure.models import ChannelIdentityRow, PersonRow
from nexus.modules.knowledge.application.forget import ForgetExecutor
from nexus.modules.knowledge.domain.forget import ForgetRequest, ForgetTarget
from nexus.modules.knowledge.infrastructure.models import (
    CommitmentRow,
    EmbeddingRow,
    FactRecordRow,
    ForgetRequestRow,
    MemoryCandidateRow,
    MemorySourceInvalidationRow,
)
from nexus.modules.knowledge.infrastructure.repositories import (
    SqlCommitmentRepository,
    SqlFactRepository,
    SqlForgetRequestLog,
    SqlForgetStore,
)
from nexus.shared.application.embedding import EmbeddingRequest, EmbeddingResponse
from nexus.shared.infra.audit import AuditLogRow, SqlAuditTrail
from nexus.shared.infra.db import Base
from nexus.shared.infra.outbox import OutboxRow

pytestmark = pytest.mark.integration
NOW = datetime(2026, 11, 1, tzinfo=UTC)
Factory = async_sessionmaker[AsyncSession]


@pytest.fixture(scope="module")
def recall_database_url() -> Iterator[str]:
    container = (
        DockerContainer("pgvector/pgvector:pg17")
        .with_env("POSTGRES_USER", "recall_test")
        .with_env("POSTGRES_PASSWORD", "isolated_test_only")
        .with_env("POSTGRES_DB", "recall_test")
        .with_exposed_ports(5432)
    )
    with container:
        wait_for_logs(container, "database system is ready to accept connections", timeout=60)
        host = container.get_container_host_ip()
        port = container.get_exposed_port(5432)
        yield f"postgresql+asyncpg://recall_test:isolated_test_only@{host}:{port}/recall_test"


@pytest.fixture
async def recall_factory(recall_database_url: str) -> AsyncIterator[Factory]:
    schema = f"recall_test_{uuid4().hex}"
    admin = create_async_engine(recall_database_url)
    async with admin.begin() as connection:
        await connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        recall_database_url,
        connect_args={"server_settings": {"search_path": f"{schema},public"}},
    )
    tables = [
        Base.metadata.tables[name]
        for name in (
            ConversationRow.__tablename__,
            MessageRow.__tablename__,
            EpisodeRow.__tablename__,
            EpisodeSourceRow.__tablename__,
            EpisodeSourceBlockRow.__tablename__,
            EmbeddingRow.__tablename__,
            PersonRow.__tablename__,
            ChannelIdentityRow.__tablename__,
            FactRecordRow.__tablename__,
            MemoryCandidateRow.__tablename__,
            MemorySourceInvalidationRow.__tablename__,
            OutboxRow.__tablename__,
            CommitmentRow.__tablename__,
            SocialDeliveryRow.__tablename__,
            SocialDeliverySourceRow.__tablename__,
            ForgetRequestRow.__tablename__,
            AuditLogRow.__tablename__,
        )
    ]
    try:
        async with engine.begin() as connection:
            await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


class FakeEmbedding:
    model_id = "isolated-embedding"
    model_revision = "r1"
    dimension = 1024

    def __init__(self, *, paused: bool = False) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        if not paused:
            self.release.set()
        self.calls = 0

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return EmbeddingResponse(
            vectors=tuple((1.0, *([0.0] * 1023)) for _ in request.inputs),
            model_id=self.model_id,
            model_revision=self.model_revision,
            dimension=self.dimension,
        )


async def seed_messages(
    factory: Factory,
    *,
    tenant: str,
    conversation: str,
    bodies: Sequence[str],
    sender: str = "user-a",
) -> tuple[HistoryMessage, ...]:
    items = tuple(
        HistoryMessage(
            message_id=f"{conversation}-{index}",
            sender_channel_user_id=sender,
            occurred_at=NOW + timedelta(seconds=index),
            content={"parts": [{"type": "text", "text": body}]},
        )
        for index, body in enumerate(bodies, start=1)
    )
    async with factory() as session:
        session.add(
            ConversationRow(
                conversation_id=conversation,
                tenant_id=tenant,
                channel_type="test",
                channel_instance_id="instance-a",
                kind="direct",
            )
        )
        await session.flush()
        session.add_all(
            [
                MessageRow(
                    message_id=item.message_id,
                    conversation_id=conversation,
                    channel_sequence=index,
                    sender_channel_user_id=item.sender_channel_user_id,
                    content=dict(item.content),
                    occurred_at=item.occurred_at,
                )
                for index, item in enumerate(items, start=1)
            ]
        )
        await session.commit()
    return items


def episode(item: HistoryMessage, *, conversation: str, tenant: str) -> Episode:
    parts = item.content["parts"]
    return Episode(
        episode_id="episode-a",
        tenant_id=tenant,
        channel_type="test",
        channel_instance_id="instance-a",
        subject_identity_id="identity-a",
        subject_channel_user_id="user-a",
        conversation_id=conversation,
        source_message_id=item.message_id,
        context_message_id=None,
        category=EpisodeCategory.OTHER,
        quote=str(parts[0]["text"]),
        context_quote="",
        event_date=NOW.date(),
        occurred_at=item.occurred_at,
        last_confirmed_at=item.occurred_at,
        confirmations=1,
        visibility=EpisodeVisibility.PRIVATE,
    )


def pending(*, tenant: str, conversation: str) -> PendingMessage:
    return PendingMessage(
        message_id="next-message",
        tenant_id=tenant,
        workspace_id=None,
        conversation_id=conversation,
        channel_type="test",
        channel_instance_id="instance-a",
        conversation_kind=ConversationKind.DIRECT,
        sender_channel_user_id="user-a",
        occurred_at=NOW + timedelta(minutes=1),
        channel_sequence=100,
        content={"parts": [{"type": "text", "text": "之前说了什么"}]},
    )


class FixedClock:
    def now(self) -> datetime:
        return NOW + timedelta(minutes=2)


async def lookup_identity(tenant_id: str, identity_id: str) -> tuple[str, str, str] | None:
    if tenant_id != "tenant-a" or identity_id != "identity-a":
        return None
    return ("test", "instance-a", "user-a")


async def seed_forget_data(
    factory: Factory,
) -> tuple[SqlEpisodeStore, SqlEpisodicRecall, HistoryMessage]:
    source, keep = await seed_messages(
        factory,
        tenant="tenant-a",
        conversation="conversation-a",
        bodies=("我住在成都，最近爱散步", "我喜欢早晨听音乐"),
    )
    async with factory() as session:
        session.add(
            ChannelIdentityRow(
                identity_id="identity-a",
                tenant_id="tenant-a",
                channel_type="test",
                channel_instance_id="instance-a",
                channel_user_id="user-a",
            )
        )
        await session.flush()
        session.add(
            FactRecordRow(
                fact_id="fact-a",
                tenant_id="tenant-a",
                subject_identity_id="identity-a",
                predicate="city",
                value="成都",
                status="active",
                valid_from=NOW,
                source_candidate_id="candidate-a",
            )
        )
        await session.flush()
        session.add(
            MemoryCandidateRow(
                candidate_id="candidate-a",
                tenant_id="tenant-a",
                subject_identity_id="identity-a",
                predicate="city",
                value="成都",
                source_kind="message",
                trust_level=2,
                stated_by_identity_id="identity-a",
                source_message_id=source.message_id,
                occurred_at=NOW,
                validation_status="accepted",
                resulting_fact_id="fact-a",
            )
        )
        await session.commit()

    embedding = FakeEmbedding()
    recall = SqlEpisodicRecall(
        factory,
        embedding=embedding,
        identity_lookup=lookup_identity,
        agent_channel_user_id="agent",
    )
    assert (
        await recall.index(
            tenant_id="tenant-a", conversation_id="conversation-a", messages=(source, keep)
        )
        == 2
    )
    store = SqlEpisodeStore(factory, embedding=embedding, agent_channel_user_id="agent")
    await store.save(
        episode(source, tenant="tenant-a", conversation="conversation-a"),
        now=NOW + timedelta(minutes=1),
    )
    await store.save(
        replace(
            episode(keep, tenant="tenant-a", conversation="conversation-a"),
            episode_id="episode-b",
        ),
        now=NOW + timedelta(minutes=1),
    )
    return store, recall, source


async def test_correction_invalidation_atomically_blocks_old_memory_sources(
    recall_factory: Factory,
) -> None:
    episodes, recall, source = await seed_forget_data(recall_factory)
    source_is_valid = _make_response_source_validity(recall_factory)
    source_refs = (
        f"msg:{source.message_id}",
        "fact:fact-a",
        "episode:episode-a",
        "commitment:commitment-a",
    )
    async with recall_factory() as session:
        session.add_all(
            [
                CommitmentRow(
                    commitment_id="commitment-a",
                    tenant_id="tenant-a",
                    workspace_id=None,
                    conversation_id="conversation-a",
                    created_by_identity_id="identity-a",
                    created_by_channel_user_id="user-a",
                    debtor_channel_user_id="user-a",
                    debtor_label="我",
                    creditor_channel_user_id="agent",
                    creditor_label="你",
                    obligation="一顿饭",
                    source_message_id=source.message_id,
                    source_quote="记一下：小王欠我：一顿饭",
                    status="open",
                    requested_at=NOW,
                    confirmed_at=NOW,
                ),
                CommitmentRow(
                    commitment_id="commitment-pending",
                    tenant_id="tenant-a",
                    workspace_id=None,
                    conversation_id="conversation-a",
                    created_by_identity_id="identity-a",
                    created_by_channel_user_id="user-a",
                    debtor_channel_user_id="user-a",
                    debtor_label="我",
                    creditor_channel_user_id="agent",
                    creditor_label="你",
                    obligation="一顿饭",
                    source_message_id=source.message_id,
                    source_quote="记一下：小王欠我：一顿饭",
                    status="awaiting_confirmation",
                    requested_at=NOW,
                ),
            ]
        )
        await session.commit()
    assert await source_is_valid(
        "tenant-a", "conversation-a", "instance-a", source.message_id, source_refs
    )
    assert await source_is_valid(
        "tenant-a", "conversation-a", "instance-a", "conversation-a-2", ("fact:fact-a",)
    )
    assert await source_is_valid(
        "tenant-a", "conversation-a", "instance-a", "conversation-a-2", ("episode:episode-a",)
    )
    assert await source_is_valid(
        "tenant-a", "conversation-a", "instance-a", "conversation-a-2", ("commitment:commitment-a",)
    )
    facts = SqlFactRepository(recall_factory, source_fence=SqlEpisodicRecall.fence_memory_sources)

    changed = await facts.invalidate_source(
        tenant_id="tenant-a",
        subject_identity_id="identity-a",
        source_message_id=source.message_id,
        correction_message_id="conversation-a-2",
        reason_code="corrected",
        at=NOW + timedelta(days=1),
    )

    assert changed == 1
    assert await facts.source_invalidated(tenant_id="tenant-a", source_message_id=source.message_id)
    assert await facts.is_correction_message(tenant_id="tenant-a", message_id="conversation-a-2")
    assert not await source_is_valid(
        "tenant-a", "conversation-a", "instance-a", source.message_id, source_refs
    )
    assert not await source_is_valid(
        "tenant-a", "conversation-a", "instance-a", "conversation-a-2", ("fact:fact-a",)
    )
    assert not await source_is_valid(
        "tenant-a", "conversation-a", "instance-a", "conversation-a-2", ("episode:episode-a",)
    )
    assert not await source_is_valid(
        "tenant-a", "conversation-a", "instance-a", "conversation-a-2", ("commitment:commitment-a",)
    )
    commitments = SqlCommitmentRepository(recall_factory)
    assert await commitments.list_open(tenant_id="tenant-a", conversation_id="conversation-a") == ()
    assert (
        await commitments.find_pending(
            tenant_id="tenant-a",
            conversation_id="conversation-a",
            created_by_channel_user_id="user-a",
        )
        is None
    )
    assert not await source_is_valid(
        "tenant-b", "conversation-a", "instance-a", source.message_id, source_refs
    )
    async with recall_factory() as session:
        block = await session.get(EpisodeSourceBlockRow, source.message_id)
        fact = await session.get(FactRecordRow, "fact-a")
    assert block is not None and block.reason_code == "expired"
    assert fact is not None and fact.status == "retracted"
    assert (
        await recall.index(
            tenant_id="tenant-a", conversation_id="conversation-a", messages=(source,)
        )
        == 0
    )
    recalled_messages = await recall.recall(
        tenant_id="tenant-a",
        conversation_id="conversation-a",
        query="我住在成都",
        limit=10,
    )
    assert source.message_id not in {message.message_id for message in recalled_messages}

    pending = PendingMessage(
        message_id="conversation-a-3",
        conversation_id="conversation-a",
        tenant_id="tenant-a",
        workspace_id=None,
        channel_type="test",
        channel_instance_id="instance-a",
        conversation_kind=ConversationKind.DIRECT,
        sender_channel_user_id="user-a",
        occurred_at=NOW + timedelta(seconds=3),
        content={"parts": [{"type": "text", "text": "我住在成都吗"}]},
        channel_sequence=3,
    )
    episode_candidates = await episodes.candidates(
        item=pending,
        subjects=("user-a",),
        query="我住在成都吗",
        limit=10,
    )
    assert "episode-a" not in {episode.episode_id for episode, _ in episode_candidates}

    history = await SqlConversationHistoryQuery(recall_factory).recent_messages(
        conversation_id="conversation-a",
        cursor=HistoryCursor(
            occurred_at=NOW + timedelta(seconds=3),
            channel_sequence=3,
            message_id="conversation-a-3",
        ),
        limit=10,
    )
    assert source.message_id not in {message.message_id for message in history}


async def test_correction_cancels_only_unpublished_replies_to_invalidated_source(
    recall_factory: Factory,
) -> None:
    _, _, source = await seed_forget_data(recall_factory)

    def reply_payload(reply_to: str, response_id: str) -> dict[str, object]:
        return CanonicalResponse.model_validate(
            {
                "schema_version": "1.0",
                "response_id": response_id,
                "created_at": NOW,
                "scope": {"tenant_id": "tenant-a"},
                "channel": {"channel_type": "test", "channel_instance_id": "instance-a"},
                "conversation_id": "conversation-a",
                "action": "reply",
                "reply_to": {"message_id": reply_to, "quote": False},
                "content_parts": [{"type": "text", "text": "你住在成都"}],
                "idempotency_key": f"{response_id}-key",
            }
        ).model_dump(mode="json", exclude_none=True)

    pending_id = "response-pending"
    published_id = "response-published"
    unrelated_id = "response-unrelated"
    async with recall_factory() as session:
        session.add_all(
            [
                OutboxRow(
                    aggregate_type="conversation",
                    aggregate_id="conversation-a",
                    event_type="response.ready",
                    payload=reply_payload(source.message_id, pending_id),
                ),
                OutboxRow(
                    aggregate_type="conversation",
                    aggregate_id="conversation-a",
                    event_type="response.ready",
                    payload=reply_payload(source.message_id, published_id),
                    published_at=NOW,
                ),
                OutboxRow(
                    aggregate_type="conversation",
                    aggregate_id="conversation-a",
                    event_type="response.ready",
                    payload=reply_payload("conversation-a-2", unrelated_id),
                ),
            ]
        )
        await session.commit()

    facts = SqlFactRepository(recall_factory, source_fence=SqlEpisodicRecall.fence_memory_sources)
    await facts.invalidate_source(
        tenant_id="tenant-a",
        subject_identity_id="identity-a",
        source_message_id=source.message_id,
        correction_message_id="conversation-a-2",
        reason_code="corrected",
        at=NOW + timedelta(days=1),
    )

    async with recall_factory() as session:
        rows = (await session.scalars(select(OutboxRow))).all()
    by_response_id = {row.payload["response_id"]: row for row in rows}
    cancelled = by_response_id[pending_id].payload
    assert cancelled["action"] == "no_reply"
    assert "content_parts" not in cancelled
    assert cancelled["ext"] == {"cancellation_reason": "memory_source_corrected"}
    assert by_response_id[published_id].payload["action"] == "reply"
    assert by_response_id[unrelated_id].payload["action"] == "reply"


async def test_correction_source_fence_failure_rolls_back_fact_invalidation(
    recall_factory: Factory,
) -> None:
    _, _, source = await seed_forget_data(recall_factory)

    async def failing_fence(
        session: AsyncSession,
        tenant_id: str,
        source_ids: Sequence[str],
        reason_code: str,
    ) -> None:
        await SqlEpisodicRecall.fence_memory_sources(session, tenant_id, source_ids, reason_code)
        raise RuntimeError("simulated source-fence failure")

    facts = SqlFactRepository(recall_factory, source_fence=failing_fence)
    with pytest.raises(RuntimeError, match="simulated source-fence failure"):
        await facts.invalidate_source(
            tenant_id="tenant-a",
            subject_identity_id="identity-a",
            source_message_id=source.message_id,
            correction_message_id="conversation-a-2",
            reason_code="corrected",
            at=NOW + timedelta(days=1),
        )

    async with recall_factory() as session:
        block = await session.get(EpisodeSourceBlockRow, source.message_id)
        fact = await session.get(FactRecordRow, "fact-a")
        invalidation = await session.get(
            MemorySourceInvalidationRow, ("tenant-a", source.message_id)
        )
    assert block is None or block.reason_code == "private"
    assert fact is not None and fact.status == "active"
    assert invalidation is None


async def test_forgetting_source_cancels_its_open_commitment(
    recall_factory: Factory,
) -> None:
    _, _, source = await seed_forget_data(recall_factory)
    async with recall_factory() as session:
        session.add(
            CommitmentRow(
                commitment_id="commitment-forget",
                tenant_id="tenant-a",
                workspace_id=None,
                conversation_id="conversation-a",
                created_by_identity_id="identity-a",
                created_by_channel_user_id="user-a",
                debtor_channel_user_id="user-a",
                debtor_label="我",
                creditor_channel_user_id="agent",
                creditor_label="你",
                obligation="一顿饭",
                source_message_id=source.message_id,
                source_quote="记一下：小王欠我：一顿饭",
                status="open",
                requested_at=NOW,
                confirmed_at=NOW,
            )
        )
        await session.commit()

    deleted = await SqlForgetStore(
        recall_factory, source_fence=SqlEpisodicRecall.fence_forgotten_sources
    ).delete_candidates(
        tenant_id="tenant-a", subject_identity_id="identity-a", predicates=("city",)
    )

    assert deleted == 1
    async with recall_factory() as session:
        commitment = await session.get(CommitmentRow, "commitment-forget")
    assert commitment is not None and commitment.status == "cancelled"
    assert (
        await SqlCommitmentRepository(recall_factory).list_open(
            tenant_id="tenant-a", conversation_id="conversation-a"
        )
        == ()
    )


async def test_forget_blocks_reindex_and_keeps_other_tenants(recall_factory: Factory) -> None:
    first, not_indexed, unrelated = await seed_messages(
        recall_factory,
        tenant="tenant-a",
        conversation="conversation-a",
        bodies=("我住在成都，最近爱散步", "我以前在成都工作", "今天的天气真不错"),
    )
    (other,) = await seed_messages(
        recall_factory,
        tenant="tenant-b",
        conversation="conversation-b",
        bodies=("我住在成都，最近爱散步",),
    )
    embedding = FakeEmbedding()
    recall = SqlEpisodicRecall(recall_factory, embedding=embedding)
    assert (
        await recall.index(
            tenant_id="tenant-a", conversation_id="conversation-a", messages=(first, unrelated)
        )
        == 2
    )
    assert (
        await recall.index(
            tenant_id="tenant-b", conversation_id="conversation-b", messages=(other,)
        )
        == 1
    )

    assert await recall.purge_containing_text(tenant_id="tenant-a", fragments=("成都",)) == 1
    assert (
        await recall.index(
            tenant_id="tenant-a",
            conversation_id="conversation-a",
            messages=(first, not_indexed, unrelated),
        )
        == 0
    )
    assert {
        hit.message_id
        for hit in await recall.recall(
            tenant_id="tenant-b", conversation_id="conversation-b", query="成都"
        )
    } == {other.message_id}
    history = await SqlConversationHistoryQuery(recall_factory).recent_messages(
        conversation_id="conversation-a",
        cursor=HistoryCursor(
            occurred_at=NOW + timedelta(minutes=1),
            channel_sequence=100,
            message_id="next-message",
        ),
        limit=10,
    )
    assert [item.message_id for item in history] == [unrelated.message_id]


async def test_inflight_message_embedding_cannot_restore_a_forgotten_vector(
    recall_factory: Factory,
) -> None:
    (item,) = await seed_messages(
        recall_factory,
        tenant="tenant-a",
        conversation="conversation-a",
        bodies=("我住在成都，最近爱散步",),
    )
    embedding = FakeEmbedding(paused=True)
    recall = SqlEpisodicRecall(recall_factory, embedding=embedding)
    indexing = asyncio.create_task(
        recall.index(tenant_id="tenant-a", conversation_id="conversation-a", messages=(item,))
    )
    try:
        await asyncio.wait_for(embedding.started.wait(), timeout=5)
        assert await recall.purge_containing_text(tenant_id="tenant-a", fragments=("成都",)) == 0
    finally:
        embedding.release.set()
    assert await asyncio.wait_for(indexing, timeout=5) == 0
    async with recall_factory() as session:
        assert await session.scalar(select(EmbeddingRow.embedding_id)) is None


async def test_forget_hides_episode_and_evidence_and_blocks_inflight_episode_vector(
    recall_factory: Factory,
) -> None:
    (item,) = await seed_messages(
        recall_factory,
        tenant="tenant-a",
        conversation="conversation-a",
        bodies=("我住在成都，最近爱散步",),
    )
    embedding = FakeEmbedding(paused=True)
    store = SqlEpisodeStore(recall_factory, embedding=embedding, agent_channel_user_id="agent")
    saving = asyncio.create_task(
        store.save(
            episode(item, tenant="tenant-a", conversation="conversation-a"),
            now=NOW + timedelta(minutes=1),
        )
    )
    try:
        await asyncio.wait_for(embedding.started.wait(), timeout=5)
        assert (
            await SqlEpisodicRecall(recall_factory).purge_containing_text(
                tenant_id="tenant-a", fragments=("成都",)
            )
            == 0
        )
    finally:
        embedding.release.set()
    await asyncio.wait_for(saving, timeout=5)

    request = pending(tenant="tenant-a", conversation="conversation-a")
    assert await store.candidates(item=request, subjects=("user-a",), query="成都", limit=10) == ()
    async with recall_factory() as session:
        assert await session.scalar(select(EmbeddingRow.embedding_id)) is None
        refs = await SqlEvidenceRepository(session).find_existing(
            (EvidenceRef(kind=EvidenceKind.EPISODE, ref_id="episode-a"),),
            conversation_id="conversation-a",
            requester="user-a",
            at=request.occurred_at,
        )
    assert refs == set()


async def test_private_episode_remains_visible_to_its_owner_until_forgotten(
    recall_factory: Factory,
) -> None:
    (item,) = await seed_messages(
        recall_factory,
        tenant="tenant-a",
        conversation="conversation-a",
        bodies=("我住在成都，最近爱散步",),
    )
    store = SqlEpisodeStore(
        recall_factory, embedding=FakeEmbedding(), agent_channel_user_id="agent"
    )
    await store.save(
        episode(item, tenant="tenant-a", conversation="conversation-a"),
        now=NOW + timedelta(minutes=1),
    )
    request = pending(tenant="tenant-a", conversation="conversation-a")
    available = await store.candidates(item=request, subjects=("user-a",), query="成都", limit=10)
    assert len(available) == 1
    async with recall_factory() as session:
        refs = await SqlEvidenceRepository(session).find_existing(
            (EvidenceRef(kind=EvidenceKind.EPISODE, ref_id="episode-a"),),
            conversation_id="conversation-a",
            requester="user-a",
            at=request.occurred_at,
        )
    assert refs == {"episode:episode-a"}

    assert (
        await SqlEpisodicRecall(recall_factory).purge_containing_text(
            tenant_id="tenant-a", fragments=("成都",)
        )
        == 1
    )
    assert await store.candidates(item=request, subjects=("user-a",), query="成都", limit=10) == ()
    async with recall_factory() as session:
        assert await session.scalar(select(EmbeddingRow.embedding_id)) is None


async def test_forgotten_context_cannot_support_a_retained_episode(
    recall_factory: Factory,
) -> None:
    context, source = await seed_messages(
        recall_factory,
        tenant="tenant-a",
        conversation="conversation-a",
        bodies=("你以前在成都住过吗", "是的，我最近喜欢散步"),
    )
    async with recall_factory() as session:
        context_row = await session.get(MessageRow, context.message_id)
        assert context_row is not None
        context_row.sender_channel_user_id = "agent"
        await session.commit()
    initial = episode(source, tenant="tenant-a", conversation="conversation-a")
    contextual = replace(
        initial,
        context_message_id=context.message_id,
        context_quote="你以前在成都住过吗",
    )
    store = SqlEpisodeStore(recall_factory, agent_channel_user_id="agent")
    await store.save(contextual, now=NOW + timedelta(minutes=1))
    request = pending(tenant="tenant-a", conversation="conversation-a")
    available = await store.candidates(item=request, subjects=("user-a",), query="成都", limit=10)
    assert len(available) == 1

    await SqlEpisodicRecall(recall_factory).purge_containing_text(
        tenant_id="tenant-a", fragments=("成都",)
    )
    assert await store.candidates(item=request, subjects=("user-a",), query="成都", limit=10) == ()
    async with recall_factory() as session:
        refs = await SqlEvidenceRepository(session).find_existing(
            (EvidenceRef(kind=EvidenceKind.EPISODE, ref_id="episode-a"),),
            conversation_id="conversation-a",
            requester="user-a",
            at=request.occurred_at,
        )
    assert refs == set()


async def test_exact_forgotten_source_is_fenced_without_a_text_fragment(
    recall_factory: Factory,
) -> None:
    (item,) = await seed_messages(
        recall_factory,
        tenant="tenant-a",
        conversation="conversation-a",
        bodies=("我最近说过一件有来源的事情",),
    )
    embedding = FakeEmbedding()
    recall = SqlEpisodicRecall(recall_factory, embedding=embedding)
    assert (
        await recall.index(tenant_id="tenant-a", conversation_id="conversation-a", messages=(item,))
        == 1
    )
    assert (
        await recall.purge_sources(tenant_id="tenant-a", source_message_ids=(item.message_id,)) == 1
    )
    assert (
        await recall.index(tenant_id="tenant-a", conversation_id="conversation-a", messages=(item,))
        == 0
    )
    async with recall_factory() as session:
        block = await session.get(EpisodeSourceBlockRow, item.message_id)
        assert block is not None and block.reason_code == "forgotten"


async def test_text_purge_is_scoped_to_subject_and_direct_agent_replies(
    recall_factory: Factory,
) -> None:
    (subject,) = await seed_messages(
        recall_factory,
        tenant="tenant-a",
        conversation="conversation-a",
        bodies=("我住在成都，最近爱散步",),
    )
    (other,) = await seed_messages(
        recall_factory,
        tenant="tenant-a",
        conversation="conversation-b",
        bodies=("我也住在成都，周末常爬山",),
        sender="user-b",
    )
    agent = HistoryMessage(
        message_id="agent-reply",
        sender_channel_user_id="agent",
        occurred_at=NOW + timedelta(seconds=2),
        content={"parts": [{"type": "text", "text": "你住成都呀，很不错"}]},
    )
    async with recall_factory() as session:
        session.add(
            MessageRow(
                message_id=agent.message_id,
                conversation_id="conversation-a",
                channel_sequence=2,
                sender_channel_user_id=agent.sender_channel_user_id,
                content=dict(agent.content),
                occurred_at=agent.occurred_at,
            )
        )
        await session.commit()
    recall = SqlEpisodicRecall(
        recall_factory,
        embedding=FakeEmbedding(),
        identity_lookup=lookup_identity,
        agent_channel_user_id="agent",
    )
    assert (
        await recall.index(
            tenant_id="tenant-a", conversation_id="conversation-a", messages=(subject, agent)
        )
        == 2
    )
    assert (
        await recall.index(
            tenant_id="tenant-a", conversation_id="conversation-b", messages=(other,)
        )
        == 1
    )
    assert (
        await recall.purge_containing_text(
            tenant_id="tenant-a", subject_identity_id="identity-a", fragments=("成都",)
        )
        == 2
    )
    async with recall_factory() as session:
        blocked = set((await session.scalars(select(EpisodeSourceBlockRow.message_id))).all())
        remaining = set((await session.scalars(select(EmbeddingRow.object_id))).all())
    assert blocked == {subject.message_id, agent.message_id}
    assert remaining == {other.message_id}


async def test_text_purge_treats_wildcards_as_literal_characters(
    recall_factory: Factory,
) -> None:
    matched, other = await seed_messages(
        recall_factory,
        tenant="tenant-a",
        conversation="conversation-a",
        bodies=("我的代号是 A_B，今天刚改的", "我的代号是 AXB，今天刚改的"),
    )
    recall = SqlEpisodicRecall(recall_factory, embedding=FakeEmbedding())
    assert (
        await recall.index(
            tenant_id="tenant-a", conversation_id="conversation-a", messages=(matched, other)
        )
        == 2
    )
    assert await recall.purge_containing_text(tenant_id="tenant-a", fragments=("A_B",)) == 1
    async with recall_factory() as session:
        remaining = set((await session.scalars(select(EmbeddingRow.object_id))).all())
    assert remaining == {other.message_id}


async def test_scoped_text_purge_requires_a_known_identity(recall_factory: Factory) -> None:
    recall = SqlEpisodicRecall(recall_factory, embedding=FakeEmbedding())
    with pytest.raises(RuntimeError, match="身份"):
        await recall.purge_containing_text(
            tenant_id="tenant-a", subject_identity_id="identity-a", fragments=("成都",)
        )


async def test_forget_removes_only_matching_subject_episodes(
    recall_factory: Factory,
) -> None:
    forgotten, keep = await seed_messages(
        recall_factory,
        tenant="tenant-a",
        conversation="conversation-a",
        bodies=("我住在成都，最近爱散步", "我喜欢早晨听音乐"),
    )
    (other_subject,) = await seed_messages(
        recall_factory,
        tenant="tenant-a",
        conversation="conversation-b",
        bodies=("我也住在成都",),
        sender="user-b",
    )
    store = SqlEpisodeStore(recall_factory, agent_channel_user_id="agent")
    await store.save(
        episode(forgotten, tenant="tenant-a", conversation="conversation-a"),
        now=NOW + timedelta(minutes=1),
    )
    await store.save(
        replace(
            episode(keep, tenant="tenant-a", conversation="conversation-a"),
            episode_id="episode-b",
        ),
        now=NOW + timedelta(minutes=1),
    )
    await store.save(
        replace(
            episode(other_subject, tenant="tenant-a", conversation="conversation-b"),
            episode_id="episode-c",
            subject_identity_id="identity-b",
            subject_channel_user_id="user-b",
        ),
        now=NOW + timedelta(minutes=1),
    )
    assert await store.forget_with_counts(
        tenant_id="tenant-a",
        subject_identity_id="identity-a",
        predicates=("city",),
        source_message_ids=(forgotten.message_id,),
        fragments=("成都",),
    ) == (1, 0)
    async with recall_factory() as session:
        episode_ids = set((await session.scalars(select(EpisodeRow.episode_id))).all())
    assert episode_ids == {"episode-b", "episode-c"}


async def test_forget_executor_deletes_related_episode_and_counts_its_vectors(
    recall_factory: Factory,
) -> None:
    store, recall, source = await seed_forget_data(recall_factory)
    executor = ForgetExecutor(
        store=SqlForgetStore(
            recall_factory, source_fence=SqlEpisodicRecall.fence_forgotten_sources
        ),
        vectors=recall,
        episodes=store,
        requests=SqlForgetRequestLog(recall_factory),
        audit=SqlAuditTrail(recall_factory),
        clock=FixedClock(),
    )
    outcome = await executor.execute(
        ForgetRequest(subject_identity_id="identity-a", predicates=("city",)),
        tenant_id="tenant-a",
    )

    assert outcome.succeeded
    assert outcome.deleted_facts == 1
    assert outcome.deleted_candidates == 1
    assert outcome.deleted_episodes == 1
    assert outcome.deleted_vectors == 2
    assert (
        await recall.index(
            tenant_id="tenant-a", conversation_id="conversation-a", messages=(source,)
        )
        == 0
    )
    async with recall_factory() as session:
        assert await session.get(FactRecordRow, "fact-a") is None
        assert await session.get(MemoryCandidateRow, "candidate-a") is None
        assert await session.get(EpisodeRow, "episode-a") is None
        assert await session.get(EpisodeRow, "episode-b") is not None
        record = await session.get(ForgetRequestRow, outcome.request_id)
        assert record is not None and record.status == "completed"
        assert {"episode", "vector_index"}.issubset(record.completed_targets)
        audit = await session.scalar(select(AuditLogRow))
        assert audit is not None
        assert audit.detail["deleted_episodes"] == 1
        assert audit.detail["deleted_vectors"] == 2
        assert "成都" not in repr(audit.detail)


async def test_fact_forgetting_also_blocks_conversation_source_in_same_commit(
    recall_factory: Factory,
) -> None:
    episode_store, _, source = await seed_forget_data(recall_factory)

    await SqlForgetStore(
        recall_factory, source_fence=SqlEpisodicRecall.fence_forgotten_sources
    ).delete_facts(tenant_id="tenant-a", subject_identity_id="identity-a", predicates=("city",))

    async with recall_factory() as session:
        assert await session.get(FactRecordRow, "fact-a") is None
        assert await session.get(MemorySourceInvalidationRow, ("tenant-a", source.message_id))
        block = await session.get(EpisodeSourceBlockRow, source.message_id)
        assert block is not None and block.reason_code == "forgotten"
        assert await session.get(EpisodeRow, "episode-a") is not None
        refs = await SqlEvidenceRepository(session).find_existing(
            (EvidenceRef(kind=EvidenceKind.EPISODE, ref_id="episode-a"),),
            conversation_id="conversation-a",
            requester="user-a",
            at=NOW + timedelta(minutes=1),
        )
        assert refs == set()
    request = pending(tenant="tenant-a", conversation="conversation-a")
    candidates = await episode_store.candidates(
        item=request, subjects=("user-a",), query="成都", limit=10
    )
    assert all(candidate.episode_id != "episode-a" for candidate, _ in candidates)


async def test_fact_and_source_fences_roll_back_together_on_failure(
    recall_factory: Factory,
) -> None:
    _, _, source = await seed_forget_data(recall_factory)

    async def failing_fence(
        session: AsyncSession, tenant_id: str, source_ids: Sequence[str]
    ) -> None:
        await SqlEpisodicRecall.fence_forgotten_sources(session, tenant_id, source_ids)
        raise RuntimeError("simulated failure")

    with pytest.raises(RuntimeError, match="simulated failure"):
        await SqlForgetStore(recall_factory, source_fence=failing_fence).delete_facts(
            tenant_id="tenant-a", subject_identity_id="identity-a", predicates=("city",)
        )

    async with recall_factory() as session:
        assert await session.get(FactRecordRow, "fact-a") is not None
        assert await session.get(MemoryCandidateRow, "candidate-a") is not None
        assert (
            await session.get(MemorySourceInvalidationRow, ("tenant-a", source.message_id)) is None
        )
        block = await session.get(EpisodeSourceBlockRow, source.message_id)
        assert block is not None and block.reason_code == "private"


async def test_fact_forgetting_blocks_inflight_source_embedding(
    recall_factory: Factory,
) -> None:
    _, _, source = await seed_forget_data(recall_factory)
    async with recall_factory() as session:
        await session.execute(
            delete(EmbeddingRow).where(
                EmbeddingRow.tenant_id == "tenant-a",
                EmbeddingRow.object_type == "message",
                EmbeddingRow.object_id == source.message_id,
            )
        )
        block = await session.get(EpisodeSourceBlockRow, source.message_id)
        assert block is not None
        await session.delete(block)
        await session.commit()

    embedding = FakeEmbedding(paused=True)
    recall = SqlEpisodicRecall(recall_factory, embedding=embedding)
    indexing = asyncio.create_task(
        recall.index(tenant_id="tenant-a", conversation_id="conversation-a", messages=(source,))
    )
    try:
        await asyncio.wait_for(embedding.started.wait(), timeout=5)
        await SqlForgetStore(
            recall_factory, source_fence=SqlEpisodicRecall.fence_forgotten_sources
        ).delete_facts(tenant_id="tenant-a", subject_identity_id="identity-a", predicates=("city",))
    finally:
        embedding.release.set()
    assert await asyncio.wait_for(indexing, timeout=5) == 0
    async with recall_factory() as session:
        restored = await session.scalar(
            select(EmbeddingRow.embedding_id).where(
                EmbeddingRow.tenant_id == "tenant-a",
                EmbeddingRow.object_type == "message",
                EmbeddingRow.object_id == source.message_id,
            )
        )
        assert restored is None


async def test_missing_source_prevents_fact_forgetting(
    recall_factory: Factory,
) -> None:
    await seed_forget_data(recall_factory)
    async with recall_factory() as session:
        candidate = await session.get(MemoryCandidateRow, "candidate-a")
        assert candidate is not None
        candidate.source_message_id = "missing-source"
        await session.commit()

    with pytest.raises(ValueError, match="missing or out-of-tenant"):
        await SqlForgetStore(
            recall_factory, source_fence=SqlEpisodicRecall.fence_forgotten_sources
        ).delete_facts(tenant_id="tenant-a", subject_identity_id="identity-a", predicates=("city",))

    async with recall_factory() as session:
        assert await session.get(FactRecordRow, "fact-a") is not None
        assert await session.get(MemoryCandidateRow, "candidate-a") is not None
        assert (
            await session.get(MemorySourceInvalidationRow, ("tenant-a", "missing-source")) is None
        )


async def test_unwired_transaction_fence_refuses_fact_and_candidate_deletion(
    recall_factory: Factory,
) -> None:
    _, _, source = await seed_forget_data(recall_factory)
    store = SqlForgetStore(recall_factory)
    with pytest.raises(RuntimeError, match="not configured"):
        await store.delete_facts(
            tenant_id="tenant-a", subject_identity_id="identity-a", predicates=("city",)
        )
    with pytest.raises(RuntimeError, match="not configured"):
        await store.delete_candidates(
            tenant_id="tenant-a", subject_identity_id="identity-a", predicates=("city",)
        )
    async with recall_factory() as session:
        assert await session.get(FactRecordRow, "fact-a") is not None
        assert await session.get(MemoryCandidateRow, "candidate-a") is not None
        assert (
            await session.get(MemorySourceInvalidationRow, ("tenant-a", source.message_id)) is None
        )


async def test_other_tenants_source_cannot_be_fenced_or_forgotten(
    recall_factory: Factory,
) -> None:
    await seed_forget_data(recall_factory)
    (other_source,) = await seed_messages(
        recall_factory,
        tenant="tenant-b",
        conversation="conversation-b",
        bodies=("我住在成都",),
        sender="user-b",
    )
    async with recall_factory() as session:
        candidate = await session.get(MemoryCandidateRow, "candidate-a")
        assert candidate is not None
        candidate.source_message_id = other_source.message_id
        await session.commit()

    with pytest.raises(ValueError, match="missing or out-of-tenant"):
        await SqlForgetStore(
            recall_factory, source_fence=SqlEpisodicRecall.fence_forgotten_sources
        ).delete_facts(tenant_id="tenant-a", subject_identity_id="identity-a", predicates=("city",))

    async with recall_factory() as session:
        assert await session.get(FactRecordRow, "fact-a") is not None
        assert await session.get(MemoryCandidateRow, "candidate-a") is not None
        assert await session.get(EpisodeSourceBlockRow, other_source.message_id) is None
        assert (
            await session.get(MemorySourceInvalidationRow, ("tenant-a", other_source.message_id))
            is None
        )


async def test_candidate_forgetting_rejects_another_subjects_source_fence(
    recall_factory: Factory,
) -> None:
    _, _, source = await seed_forget_data(recall_factory)
    async with recall_factory() as session:
        session.add(
            MemorySourceInvalidationRow(
                tenant_id="tenant-a",
                source_message_id=source.message_id,
                subject_identity_id="identity-b",
                reason_code="corrected",
            )
        )
        await session.commit()

    with pytest.raises(ValueError, match="different subject"):
        await SqlForgetStore(
            recall_factory, source_fence=SqlEpisodicRecall.fence_forgotten_sources
        ).delete_candidates(
            tenant_id="tenant-a", subject_identity_id="identity-a", predicates=("city",)
        )

    async with recall_factory() as session:
        assert await session.get(MemoryCandidateRow, "candidate-a") is not None
        invalidation = await session.get(
            MemorySourceInvalidationRow, ("tenant-a", source.message_id)
        )
        assert invalidation is not None
        assert invalidation.subject_identity_id == "identity-b"
        assert invalidation.reason_code == "corrected"
        block = await session.get(EpisodeSourceBlockRow, source.message_id)
        assert block is not None and block.reason_code == "private"


async def test_forget_fences_remain_atomic_while_conversation_is_locked(
    recall_factory: Factory,
) -> None:
    _, _, source = await seed_forget_data(recall_factory)
    waiting_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def waiting_fence(
        session: AsyncSession, tenant_id: str, source_ids: Sequence[str]
    ) -> None:
        pid = await session.scalar(select(func.pg_backend_pid()))
        assert pid is not None
        waiting_pid.set_result(pid)
        await SqlEpisodicRecall.fence_forgotten_sources(session, tenant_id, source_ids)

    async with recall_factory() as holder:
        holder_pid = await holder.scalar(select(func.pg_backend_pid()))
        assert holder_pid is not None
        await holder.execute(
            select(ConversationRow.conversation_id)
            .where(ConversationRow.conversation_id == "conversation-a")
            .with_for_update()
        )
        task = asyncio.create_task(
            SqlForgetStore(recall_factory, source_fence=waiting_fence).delete_facts(
                tenant_id="tenant-a", subject_identity_id="identity-a", predicates=("city",)
            )
        )
        try:
            pid = await asyncio.wait_for(waiting_pid, timeout=5)
            async with recall_factory() as observer:

                async def wait_for_lock() -> None:
                    while True:
                        blockers = await observer.scalar(select(func.pg_blocking_pids(pid)))
                        if blockers is None:
                            raise RuntimeError("Database did not return blocking process IDs")
                        if holder_pid in blockers:
                            return
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(wait_for_lock(), timeout=5)
            async with recall_factory() as observer:
                assert await observer.get(FactRecordRow, "fact-a") is not None
                assert (
                    await observer.get(MemorySourceInvalidationRow, ("tenant-a", source.message_id))
                    is None
                )
                block = await observer.get(EpisodeSourceBlockRow, source.message_id)
                assert block is not None and block.reason_code == "private"
            assert not task.done()
        finally:
            await holder.commit()
            await asyncio.wait_for(task, timeout=5)
    async with recall_factory() as session:
        assert await session.get(FactRecordRow, "fact-a") is None
        assert await session.get(MemorySourceInvalidationRow, ("tenant-a", source.message_id))
        block = await session.get(EpisodeSourceBlockRow, source.message_id)
        assert block is not None and block.reason_code == "forgotten"


async def test_partial_resume_cleans_known_sources_but_requires_review(
    recall_factory: Factory,
) -> None:
    store, recall, _ = await seed_forget_data(recall_factory)
    requests = SqlForgetRequestLog(recall_factory)

    class FailedEpisodes:
        async def forget_with_counts(
            self,
            *,
            tenant_id: str,
            subject_identity_id: str,
            predicates: Sequence[str],
            source_message_ids: Sequence[str],
            fragments: Sequence[str],
        ) -> tuple[int, int]:
            raise RuntimeError("episode storage unavailable")

    executor = ForgetExecutor(
        store=SqlForgetStore(
            recall_factory, source_fence=SqlEpisodicRecall.fence_forgotten_sources
        ),
        vectors=recall,
        episodes=FailedEpisodes(),
        requests=requests,
        audit=SqlAuditTrail(recall_factory),
        clock=FixedClock(),
    )
    initial = await executor.execute(
        ForgetRequest(subject_identity_id="identity-a", predicates=("city",)),
        tenant_id="tenant-a",
    )
    assert initial.status == "partial"
    assert ForgetTarget.EPISODE.value in initial.failed_targets
    assert ForgetTarget.VECTOR_INDEX.value in initial.completed_targets
    assert await executor.resume(request_id=initial.request_id, tenant_id="tenant-b") is None

    resumed_executor = ForgetExecutor(
        store=SqlForgetStore(
            recall_factory, source_fence=SqlEpisodicRecall.fence_forgotten_sources
        ),
        vectors=recall,
        episodes=store,
        requests=requests,
        audit=SqlAuditTrail(recall_factory),
        clock=FixedClock(),
    )
    resumed = await resumed_executor.resume(request_id=initial.request_id, tenant_id="tenant-a")
    assert resumed is not None
    assert resumed.status == "partial"
    assert ForgetTarget.EPISODE.value in resumed.failed_targets
    assert resumed.deleted_episodes == 1
    async with recall_factory() as session:
        assert await session.get(EpisodeRow, "episode-a") is None
        assert await session.get(EpisodeRow, "episode-b") is not None
        record = await session.get(ForgetRequestRow, initial.request_id)
        assert record is not None and record.status == "partial"
        assert ForgetTarget.EPISODE.value not in record.completed_targets


async def test_recovery_after_delete_before_progress_mark_remains_partial(
    recall_factory: Factory,
) -> None:
    episodes, recall, _ = await seed_forget_data(recall_factory)
    requests = SqlForgetRequestLog(recall_factory)
    forget_request = ForgetRequest(subject_identity_id="identity-a", predicates=("city",))
    request_id = await requests.open(
        tenant_id="tenant-a", request=forget_request, requested_by="", status="pending"
    )
    assert await requests.begin(request_id=request_id, tenant_id="tenant-a") is not None
    store = SqlForgetStore(recall_factory, source_fence=SqlEpisodicRecall.fence_forgotten_sources)
    await store.delete_facts(
        tenant_id="tenant-a", subject_identity_id="identity-a", predicates=("city",)
    )

    async with recall_factory() as session:
        record = await session.get(ForgetRequestRow, request_id)
        assert record is not None
        assert record.status == "executing" and record.completed_targets == []
        record.status = "partial"
        await session.commit()

    resumed = await ForgetExecutor(
        store=store,
        vectors=recall,
        episodes=episodes,
        requests=requests,
        audit=SqlAuditTrail(recall_factory),
        clock=FixedClock(),
    ).resume(request_id=request_id, tenant_id="tenant-a")

    assert resumed is not None
    assert resumed.status == "partial"
    assert ForgetTarget.EPISODE.value in resumed.failed_targets
    assert ForgetTarget.VECTOR_INDEX.value in resumed.failed_targets


async def test_forget_request_is_claimed_by_only_one_worker(recall_factory: Factory) -> None:
    requests = SqlForgetRequestLog(recall_factory)
    request_id = await requests.open(
        tenant_id="tenant-a",
        request=ForgetRequest(subject_identity_id="identity-a"),
        requested_by="user-a",
        status="awaiting_confirmation",
    )
    transitions = await asyncio.gather(
        *(
            requests.transition_confirmation(
                request_id=request_id, tenant_id="tenant-a", status="pending", at=NOW
            )
            for _ in range(2)
        )
    )
    assert sum(transitions) == 1
    first, second = await asyncio.gather(
        requests.begin(request_id=request_id, tenant_id="tenant-a"),
        requests.begin(request_id=request_id, tenant_id="tenant-a"),
    )
    assert sum(result is not None for result in (first, second)) == 1
    assert await requests.begin(request_id=request_id, tenant_id="tenant-b") is None
    assert not await requests.transition_confirmation(
        request_id=request_id, tenant_id="tenant-a", status="cancelled", at=NOW
    )
    async with recall_factory() as session:
        record = await session.get(ForgetRequestRow, request_id)
        assert record is not None and record.status == "executing"
