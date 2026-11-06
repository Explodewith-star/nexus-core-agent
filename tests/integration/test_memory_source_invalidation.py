"""Replay-fence integration checks using a disposable PostgreSQL container."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.core.container import DockerContainer
from testcontainers.core.waiting_utils import wait_for_logs

from nexus.modules.conversation.application.ports import HistoryCursor
from nexus.modules.conversation.domain.evidence import EvidenceKind, EvidenceRef
from nexus.modules.conversation.domain.mind import Reflection
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.modules.conversation.infrastructure.models import (
    AgentPreferenceRow,
    AgentPreferenceSourceRow,
    AgentReflectionRow,
    AgentReflectionSourceRow,
    ConversationRow,
    EpisodeSourceBlockRow,
    MessageRow,
    SocialDeliveryRow,
    SocialDeliverySourceRow,
)
from nexus.modules.conversation.infrastructure.recall import _NEIGHBOURS_SQL
from nexus.modules.conversation.infrastructure.repositories import (
    SqlAgentReflectionRepository,
    SqlConversationHistoryQuery,
    SqlEvidenceRepository,
    SqlPreferenceRepository,
)
from nexus.modules.conversation.infrastructure.social import SqlSocialRepository
from nexus.modules.identity.infrastructure.models import ChannelIdentityRow, PersonRow
from nexus.modules.knowledge.application.conversation_memory import render_facts
from nexus.modules.knowledge.application.extract_memory import MemoryExtractor, ObservationRequest
from nexus.modules.knowledge.domain.validation import ValidationStatus
from nexus.modules.knowledge.infrastructure.models import (
    CommitmentRow,
    EmbeddingRow,
    FactRecordRow,
    MemoryCandidateRow,
    MemorySourceInvalidationRow,
)
from nexus.modules.knowledge.infrastructure.repositories import (
    SqlFactRepository,
    SqlForgetStore,
    SqlMemoryCandidateRepository,
)
from nexus.shared.application.llm import LlmRequest, LlmResponse, LlmUsage
from nexus.shared.infra.db import Base

pytestmark = pytest.mark.integration
NOW = datetime(2026, 11, 1, tzinfo=UTC)


async def knowledge_only_fence(
    session: AsyncSession,
    tenant_id: str,
    source_ids: Sequence[str],
    reason_code: str | None = None,
) -> None:
    """This fixture only creates knowledge tables; conversation fencing is tested separately."""


@pytest.fixture(scope="module")
def memory_database_url() -> Iterator[str]:
    container = (
        DockerContainer("pgvector/pgvector:pg17")
        .with_env("POSTGRES_USER", "memory_test")
        .with_env("POSTGRES_PASSWORD", "isolated_test_only")
        .with_env("POSTGRES_DB", "memory_test")
        .with_exposed_ports(5432)
    )
    with container:
        wait_for_logs(container, "database system is ready to accept connections", timeout=60)
        host = container.get_container_host_ip()
        port = container.get_exposed_port(5432)
        yield f"postgresql+asyncpg://memory_test:isolated_test_only@{host}:{port}/memory_test"


@pytest.fixture
async def repository(
    memory_database_url: str,
) -> AsyncIterator[tuple[SqlFactRepository, async_sessionmaker[AsyncSession], str]]:
    schema = f"memory_test_{uuid4().hex}"
    tenant_id = f"memory-invalidation-{uuid4().hex}"
    admin = create_async_engine(memory_database_url)
    async with admin.begin() as connection:
        await connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        memory_database_url,
        connect_args={"server_settings": {"search_path": f"{schema},public"}},
    )
    tables = [
        Base.metadata.tables[name]
        for name in (
            PersonRow.__tablename__,
            ChannelIdentityRow.__tablename__,
            FactRecordRow.__tablename__,
            MemoryCandidateRow.__tablename__,
            MemorySourceInvalidationRow.__tablename__,
            CommitmentRow.__tablename__,
            ConversationRow.__tablename__,
            MessageRow.__tablename__,
            EpisodeSourceBlockRow.__tablename__,
            AgentPreferenceRow.__tablename__,
            AgentPreferenceSourceRow.__tablename__,
            AgentReflectionRow.__tablename__,
            AgentReflectionSourceRow.__tablename__,
            SocialDeliveryRow.__tablename__,
            SocialDeliverySourceRow.__tablename__,
            EmbeddingRow.__tablename__,
        )
    ]
    try:
        async with engine.begin() as connection:
            await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
        factory = async_sessionmaker(engine, expire_on_commit=False)
        yield SqlFactRepository(factory, source_fence=knowledge_only_fence), factory, tenant_id
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


class FixedIdentity:
    async def resolve(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        display_name: str | None = None,
    ) -> str:
        return "identity-a"


class PausedLlm:
    def __init__(
        self, *, predicate: str = "city", value: str = "成都", snippet: str = "我住在成都"
    ) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.predicate = predicate
        self.value = value
        self.snippet = snippet

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.started.set()
        await self.release.wait()
        return LlmResponse(
            text=json.dumps(
                {
                    "candidates": [
                        {
                            "predicate": self.predicate,
                            "value": self.value,
                            "snippet": self.snippet,
                            "confidence": 0.99,
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            model=request.model,
            usage=LlmUsage(),
        )


async def prepare_extractor(
    facts: SqlFactRepository,
    factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    llm: PausedLlm,
) -> tuple[MemoryExtractor, ObservationRequest]:
    async with factory() as session:
        session.add(
            ChannelIdentityRow(
                identity_id="identity-a",
                tenant_id=tenant_id,
                channel_type="test",
                channel_instance_id="test",
                channel_user_id="user-a",
            )
        )
        await session.commit()
    return (
        MemoryExtractor(
            llm=llm,
            identity=FixedIdentity(),
            facts=facts,
            candidates=SqlMemoryCandidateRepository(factory),
        ),
        ObservationRequest(
            tenant_id=tenant_id,
            channel_type="test",
            channel_instance_id="test",
            channel_user_id="user-a",
            conversation_id="conversation-a",
            source_message_id="source-a",
            text="我住在成都",
            occurred_at=NOW,
        ),
    )


async def test_preference_and_reflection_provenance_obey_source_fences(
    repository: tuple[SqlFactRepository, async_sessionmaker[AsyncSession], str],
) -> None:
    _, factory, tenant_id = repository
    source_a = "preference-source-a"
    source_b = "preference-source-b"
    source_other_tenant = "preference-source-other-tenant"
    additional_cause = "assistant-echo-additional-cause"
    assistant_echo = "preference-source-assistant-echo"
    conversation_id = "preference-provenance-conversation"
    async with factory() as session:
        session.add_all(
            [
                ConversationRow(
                    conversation_id=conversation_id,
                    tenant_id=tenant_id,
                    channel_type="test",
                    channel_instance_id="test",
                    kind="direct",
                ),
                ConversationRow(
                    conversation_id="other-tenant-conversation",
                    tenant_id="other-tenant",
                    channel_type="test",
                    channel_instance_id="test",
                    kind="direct",
                ),
            ]
        )
        session.add_all(
            [
                MessageRow(
                    message_id=source_a,
                    conversation_id=conversation_id,
                    sender_channel_user_id="user-a",
                    content={"parts": [{"type": "text", "text": "露营"}]},
                    occurred_at=NOW,
                ),
                MessageRow(
                    message_id=source_b,
                    conversation_id=conversation_id,
                    sender_channel_user_id="user-b",
                    content={"parts": [{"type": "text", "text": "露营"}]},
                    occurred_at=NOW + timedelta(seconds=1),
                ),
                MessageRow(
                    message_id=source_other_tenant,
                    conversation_id="other-tenant-conversation",
                    sender_channel_user_id="user-c",
                    content={"parts": [{"type": "text", "text": "露营"}]},
                    occurred_at=NOW + timedelta(seconds=2),
                ),
                MessageRow(
                    message_id=additional_cause,
                    conversation_id=conversation_id,
                    sender_channel_user_id="user-c",
                    content={"parts": [{"type": "text", "text": "additional context"}]},
                    occurred_at=NOW + timedelta(seconds=2),
                    channel_sequence=2,
                ),
                MessageRow(
                    message_id=assistant_echo,
                    conversation_id=conversation_id,
                    sender_channel_user_id="agent-a",
                    content={"parts": [{"type": "text", "text": "你之前说喜欢露营"}]},
                    occurred_at=NOW + timedelta(seconds=3),
                    channel_sequence=3,
                ),
                EmbeddingRow(
                    tenant_id=tenant_id,
                    object_type="message",
                    object_id=assistant_echo,
                    model_id="synthetic",
                    model_revision="1",
                    dimension=1024,
                    embedding=[1.0] + [0.0] * 1023,
                    content_hash=assistant_echo,
                ),
                SocialDeliveryRow(
                    response_id="source-linked-response",
                    source_message_id=source_a,
                    tenant_id=tenant_id,
                    channel_type="test",
                    channel_instance_id="test",
                    agent_id="agent-a",
                    user_id="user-a",
                    conversation_id=conversation_id,
                    expected_parts=[],
                    received_ids=[assistant_echo],
                    appraisal="neutral",
                    queued_at=NOW,
                    delivered_at=NOW + timedelta(seconds=3),
                    status="delivered",
                ),
            ]
        )
        session.add_all(
            [
                SocialDeliverySourceRow(
                    response_id="source-linked-response",
                    message_id=source_a,
                ),
                SocialDeliverySourceRow(
                    response_id="source-linked-response",
                    message_id=additional_cause,
                ),
            ]
        )
        await session.commit()

    vector = "[" + ",".join(["1", *("0" for _ in range(1023))]) + "]"

    async def recalled_echo() -> list[Any]:
        async with factory() as session:
            rows = (
                await session.execute(
                    _NEIGHBOURS_SQL,
                    {
                        "t": tenant_id,
                        "o": "message",
                        "mi": "synthetic",
                        "mr": "1",
                        "c": conversation_id,
                        "q": vector,
                        "k": 5,
                        "exclude": [],
                        "no_sender_filter": True,
                        "senders": [""],
                    },
                )
            ).all()
            return list(rows)

    assert [row[0] for row in await recalled_echo()] == [assistant_echo]
    cursor = HistoryCursor(
        occurred_at=NOW + timedelta(days=1),
        channel_sequence=99,
        message_id="z",
    )
    before_history = await SqlConversationHistoryQuery(factory).recent_messages(
        conversation_id=conversation_id,
        cursor=cursor,
        limit=10,
    )
    assert assistant_echo in {item.message_id for item in before_history}

    async with factory() as session:
        session.add(
            EpisodeSourceBlockRow(
                message_id=additional_cause,
                tenant_id=tenant_id,
                reason_code="expired",
            )
        )
        await session.commit()

    assert await recalled_echo() == []
    after_additional_cause_fence = await SqlConversationHistoryQuery(factory).recent_messages(
        conversation_id=conversation_id,
        cursor=cursor,
        limit=10,
    )
    assert assistant_echo not in {item.message_id for item in after_additional_cause_fence}

    async with factory() as session:
        preferences = SqlPreferenceRepository(session)
        await preferences.record_candidate(
            agent_id="agent-a",
            topic_key="露营",
            topic="露营",
            endorser="user-a",
            occurred_at=NOW,
            source_message_id=source_a,
            tenant_id=tenant_id,
            channel_type="test",
            channel_instance_id="test",
        )
        await preferences.record_candidate(
            agent_id="agent-a",
            topic_key="露营",
            topic="露营",
            endorser="user-c",
            occurred_at=NOW + timedelta(seconds=2),
            source_message_id=source_other_tenant,
            tenant_id="other-tenant",
            channel_type="test",
            channel_instance_id="test",
        )
        await preferences.record_candidate(
            agent_id="agent-a",
            topic_key="露营",
            topic="露营",
            endorser="user-b",
            occurred_at=NOW + timedelta(seconds=1),
            source_message_id=source_b,
            tenant_id=tenant_id,
            channel_type="test",
            channel_instance_id="test",
        )
        await preferences.promote(
            agent_id="agent-a",
            topic_key="露营",
            state="like",
            strength=0.55,
        )
        reflections = SqlAgentReflectionRepository(session)
        await reflections.add(
            Reflection(
                insight="mixed source insight",
                confidence=0.5,
                created_at=NOW,
                source_message_ids=(source_a, source_b),
            ),
            agent_id="agent-a",
            subject_id="user-a",
            conversation_id=conversation_id,
        )
        await reflections.add(
            Reflection(
                insight="remaining source insight",
                confidence=0.5,
                created_at=NOW + timedelta(seconds=1),
                source_message_ids=(source_b,),
            ),
            agent_id="agent-a",
            subject_id="user-a",
            conversation_id=conversation_id,
        )
        await session.commit()

    async with factory() as session:
        preference = (
            await SqlPreferenceRepository(session).active(
                "agent-a",
                require_sources=True,
                tenant_id=tenant_id,
                channel_type="test",
                channel_instance_id="test",
            )
        )[0]
        assert preference.state.value == "like"
        assert preference.source_message_ids == (source_a, source_b)
        assert (
            len(
                await SqlAgentReflectionRepository(session).recent(
                    agent_id="agent-a",
                    subject_id="user-a",
                    limit=5,
                    require_sources=True,
                    tenant_id=tenant_id,
                    channel_type="test",
                    channel_instance_id="test",
                )
            )
            == 2
        )

    async with factory() as session:
        session.add(
            EpisodeSourceBlockRow(
                message_id=source_a,
                tenant_id=tenant_id,
                reason_code="expired",
            )
        )
        await session.commit()

    assert await recalled_echo() == []
    after_history = await SqlConversationHistoryQuery(factory).recent_messages(
        conversation_id=conversation_id,
        cursor=cursor,
        limit=10,
    )
    assert {item.message_id for item in after_history} == {source_b}
    async with factory() as session:
        evidence = await SqlEvidenceRepository(session).find_existing(
            (EvidenceRef(kind=EvidenceKind.MESSAGE, ref_id=assistant_echo),),
            conversation_id=conversation_id,
        )
        assert evidence == set()

    async with factory() as session:
        active = await SqlPreferenceRepository(session).active(
            "agent-a",
            require_sources=True,
            tenant_id=tenant_id,
            channel_type="test",
            channel_instance_id="test",
        )
        assert len(active) == 1
        assert active[0].state.value == "curious"
        assert active[0].endorsers == ("user-b",)
        assert active[0].source_message_ids == (source_b,)
        candidates = await SqlPreferenceRepository(session).candidates(
            "agent-a",
            since=NOW - timedelta(days=1),
            require_sources=True,
            tenant_id=tenant_id,
            channel_type="test",
            channel_instance_id="test",
        )
        assert candidates == [("露营", ("user-b",), 1)]
        remaining_reflections = await SqlAgentReflectionRepository(session).recent(
            agent_id="agent-a",
            subject_id="user-a",
            limit=5,
            require_sources=True,
            tenant_id=tenant_id,
            channel_type="test",
            channel_instance_id="test",
        )
        assert [item.insight for item in remaining_reflections] == ["remaining source insight"]


async def test_ambiguous_replayed_agent_text_does_not_confirm_a_source(
    repository: tuple[SqlFactRepository, async_sessionmaker[AsyncSession], str],
) -> None:
    _, factory, tenant_id = repository
    conversation_id = "ambiguous-delivery-conversation"
    echoed_message_id = "ambiguous-agent-echo"
    async with factory() as session:
        session.add(
            ConversationRow(
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                channel_type="test",
                channel_instance_id="test",
                kind="direct",
            )
        )
        for source_id, sender in (
            ("ambiguous-source-a", "user-a"),
            ("ambiguous-source-b", "user-b"),
        ):
            session.add(
                MessageRow(
                    message_id=source_id,
                    conversation_id=conversation_id,
                    sender_channel_user_id=sender,
                    content={"parts": [{"type": "text", "text": "same request"}]},
                    occurred_at=NOW,
                )
            )
        session.add(
            MessageRow(
                message_id=echoed_message_id,
                conversation_id=conversation_id,
                sender_channel_user_id="agent-a",
                content={"parts": [{"type": "text", "text": "same reply"}]},
                occurred_at=NOW + timedelta(seconds=5),
            )
        )
        session.add_all(
            [
                SocialDeliveryRow(
                    response_id="ambiguous-response-a",
                    source_message_id="ambiguous-source-a",
                    tenant_id=tenant_id,
                    channel_type="test",
                    channel_instance_id="test",
                    agent_id="agent-a",
                    user_id="user-a",
                    conversation_id=conversation_id,
                    expected_parts=["same reply"],
                    received_ids=[],
                    appraisal="neutral",
                    queued_at=NOW,
                ),
                SocialDeliveryRow(
                    response_id="ambiguous-response-b",
                    source_message_id="ambiguous-source-b",
                    tenant_id=tenant_id,
                    channel_type="test",
                    channel_instance_id="test",
                    agent_id="agent-a",
                    user_id="user-b",
                    conversation_id=conversation_id,
                    expected_parts=["same reply"],
                    received_ids=[],
                    appraisal="neutral",
                    queued_at=NOW,
                ),
            ]
        )
        await session.commit()

    async with factory() as session:
        await SqlSocialRepository(session).confirm(
            tenant_id=tenant_id,
            channel_type="test",
            channel_instance_id="test",
            agent_id="agent-a",
            conversation_id=conversation_id,
            message_id=echoed_message_id,
            occurred_at=NOW + timedelta(seconds=5),
            content={"parts": [{"type": "text", "text": "same reply"}]},
        )
        await session.commit()

    async with factory() as session:
        rows = (
            await session.scalars(
                select(SocialDeliveryRow).where(
                    SocialDeliveryRow.conversation_id == conversation_id
                )
            )
        ).all()
        assert len(rows) == 2
        assert all(row.received_ids == [] and row.delivered_at is None for row in rows)


async def test_delivered_group_agent_question_creates_bounded_obligation(
    repository: tuple[SqlFactRepository, async_sessionmaker[AsyncSession], str],
) -> None:
    _, factory, tenant_id = repository
    conversation_id = "delivered-question-conversation"
    source_id = "delivered-question-source"
    echo_id = "delivered-question-echo"
    delivered_at = NOW + timedelta(seconds=5)
    async with factory() as session:
        session.add(
            ConversationRow(
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                channel_type="test",
                channel_instance_id="test",
                kind="group",
            )
        )
        session.add_all(
            [
                MessageRow(
                    message_id=source_id,
                    conversation_id=conversation_id,
                    sender_channel_user_id="user-a",
                    content={"parts": [{"type": "text", "text": "最近去哪里玩了"}]},
                    occurred_at=NOW,
                ),
                MessageRow(
                    message_id=echo_id,
                    conversation_id=conversation_id,
                    sender_channel_user_id="agent-a",
                    content={"parts": [{"type": "text", "text": "你平时喜欢露营吗？"}]},
                    occurred_at=delivered_at,
                ),
            ]
        )
        session.add(
            SocialDeliveryRow(
                response_id="delivered-question-response",
                source_message_id=source_id,
                tenant_id=tenant_id,
                channel_type="test",
                channel_instance_id="test",
                agent_id="agent-a",
                user_id="user-a",
                conversation_id=conversation_id,
                expected_parts=["你平时喜欢露营吗？"],
                received_ids=[],
                appraisal="neutral",
                queued_at=NOW,
                track_relationship=False,
                track_question_obligation=True,
            )
        )
        await session.commit()

    async with factory() as session:
        await SqlSocialRepository(session).confirm(
            tenant_id=tenant_id,
            channel_type="test",
            channel_instance_id="test",
            agent_id="agent-a",
            conversation_id=conversation_id,
            message_id=echo_id,
            occurred_at=delivered_at,
            content={"parts": [{"type": "text", "text": "你平时喜欢露营吗？"}]},
        )
        await session.commit()

    async with factory() as session:
        conversation = await session.get(ConversationRow, conversation_id)
        assert conversation is not None
        state = ConversationState.from_dict(conversation.state or {})
        assert len(state.pending_questions) == 1
        assert state.pending_questions[0].message_id == echo_id
        assert state.pending_questions[0].channel_user_id == "user-a"
        assert state.pending_questions[0].asked_at == delivered_at
        assert state.pending_questions[0].text is None


async def test_correction_invalidates_an_already_committed_fact(
    repository: tuple[SqlFactRepository, async_sessionmaker[AsyncSession], str],
) -> None:
    facts, factory, tenant_id = repository
    llm = PausedLlm()
    llm.release.set()
    extractor, request = await prepare_extractor(facts, factory, tenant_id, llm)

    outcome = await extractor.observe(request)
    assert outcome.accepted == 1
    ledger = await facts.load_ledger(tenant_id=tenant_id, subject_identity_id="identity-a")
    assert "成都" in render_facts(ledger.facts)

    assert (
        await facts.invalidate_source(
            tenant_id=tenant_id,
            subject_identity_id="identity-a",
            source_message_id=request.source_message_id,
            correction_message_id="correction-a",
            reason_code="corrected",
            at=datetime(2026, 11, 2, tzinfo=UTC),
        )
        == 1
    )
    ledger = await facts.load_ledger(tenant_id=tenant_id, subject_identity_id="identity-a")
    assert "成都" not in render_facts(ledger.facts)
    correction_llm = PausedLlm(value="上海", snippet="我现在住上海")
    correction_llm.release.set()
    correction_extractor = MemoryExtractor(
        llm=correction_llm,
        identity=FixedIdentity(),
        facts=facts,
        candidates=SqlMemoryCandidateRepository(factory),
    )
    correction = replace(
        request,
        source_message_id="correction-a",
        text="我之前说错了，我现在住上海",
        occurred_at=datetime(2026, 11, 2, tzinfo=UTC),
    )
    corrected = await correction_extractor.observe(correction)
    assert corrected.accepted == 1
    ledger = await facts.load_ledger(tenant_id=tenant_id, subject_identity_id="identity-a")
    assert "上海" in render_facts(ledger.facts)
    assert "成都" not in render_facts(ledger.facts)


async def test_inflight_extraction_cannot_resurrect_a_corrected_source(
    repository: tuple[SqlFactRepository, async_sessionmaker[AsyncSession], str],
) -> None:
    facts, factory, tenant_id = repository
    llm = PausedLlm()
    extractor, request = await prepare_extractor(facts, factory, tenant_id, llm)
    observation = asyncio.create_task(extractor.observe(request))
    try:
        await asyncio.wait_for(llm.started.wait(), timeout=5)
        await facts.invalidate_source(
            tenant_id=tenant_id,
            subject_identity_id="identity-a",
            source_message_id=request.source_message_id,
            correction_message_id="correction-a",
            reason_code="corrected",
            at=datetime(2026, 11, 2, tzinfo=UTC),
        )
    finally:
        llm.release.set()
    outcome = await asyncio.wait_for(observation, timeout=5)
    assert outcome.error is None and outcome.source_blocked

    ledger = await facts.load_ledger(tenant_id=tenant_id, subject_identity_id="identity-a")
    assert "成都" not in render_facts(ledger.facts)
    async with factory() as session:
        candidate = await session.scalar(
            select(MemoryCandidateRow.candidate_id).where(
                MemoryCandidateRow.tenant_id == tenant_id,
                MemoryCandidateRow.source_message_id == request.source_message_id,
            )
        )
    assert candidate is None


async def test_fact_and_candidate_roll_back_together_on_storage_failure(
    repository: tuple[SqlFactRepository, async_sessionmaker[AsyncSession], str],
) -> None:
    facts, factory, tenant_id = repository
    llm = PausedLlm()
    llm.release.set()
    extractor, request = await prepare_extractor(facts, factory, tenant_id, llm)
    async with factory() as session:
        await session.execute(
            text("ALTER TABLE memory_candidates ADD CONSTRAINT memory_test_reject CHECK (false)")
        )
        await session.commit()

    with pytest.raises(IntegrityError):
        await extractor.observe(request)

    async with factory() as session:
        fact = await session.scalar(
            select(FactRecordRow.fact_id).where(FactRecordRow.tenant_id == tenant_id)
        )
        candidate = await session.scalar(
            select(MemoryCandidateRow.candidate_id).where(MemoryCandidateRow.tenant_id == tenant_id)
        )
    assert fact is None
    assert candidate is None


async def test_changed_ledger_retries_without_restoring_an_invalidated_set_member(
    repository: tuple[SqlFactRepository, async_sessionmaker[AsyncSession], str],
) -> None:
    facts, factory, tenant_id = repository
    initial_llm = PausedLlm(predicate="interest", value="摄影", snippet="我喜欢摄影")
    initial_llm.release.set()
    initial, base_request = await prepare_extractor(facts, factory, tenant_id, initial_llm)
    first = replace(base_request, text="我喜欢摄影")
    assert (await initial.observe(first)).accepted == 1

    later_llm = PausedLlm(predicate="interest", value="游泳", snippet="我喜欢游泳")
    later = MemoryExtractor(
        llm=later_llm,
        identity=FixedIdentity(),
        facts=facts,
        candidates=SqlMemoryCandidateRepository(factory),
    )
    second = replace(
        base_request,
        source_message_id="source-b",
        text="我喜欢游泳",
        occurred_at=NOW + timedelta(seconds=1),
    )
    observation = asyncio.create_task(later.observe(second))
    try:
        await asyncio.wait_for(later_llm.started.wait(), timeout=5)
        await facts.invalidate_source(
            tenant_id=tenant_id,
            subject_identity_id="identity-a",
            source_message_id=first.source_message_id,
            correction_message_id="correction-a",
            reason_code="corrected",
            at=datetime(2026, 11, 2, tzinfo=UTC),
        )
    finally:
        later_llm.release.set()
    assert (await asyncio.wait_for(observation, timeout=5)).error == "ledger_changed"

    assert (await later.observe(second)).accepted == 1
    ledger = await facts.load_ledger(tenant_id=tenant_id, subject_identity_id="identity-a")
    rendered = render_facts(ledger.facts)
    assert "游泳" in rendered
    assert "摄影" not in rendered


async def test_forget_blocks_a_concurrent_replay_of_the_forgotten_source(
    repository: tuple[SqlFactRepository, async_sessionmaker[AsyncSession], str],
) -> None:
    facts, factory, tenant_id = repository
    initial_llm = PausedLlm()
    initial_llm.release.set()
    initial, request = await prepare_extractor(facts, factory, tenant_id, initial_llm)
    assert (await initial.observe(request)).accepted == 1

    replay_llm = PausedLlm()
    replay = MemoryExtractor(
        llm=replay_llm,
        identity=FixedIdentity(),
        facts=facts,
        candidates=SqlMemoryCandidateRepository(factory),
    )
    observation = asyncio.create_task(replay.observe(request))
    try:
        await asyncio.wait_for(replay_llm.started.wait(), timeout=5)
        forget = SqlForgetStore(factory, source_fence=knowledge_only_fence)
        deleted = await forget.delete_facts(
            tenant_id=tenant_id, subject_identity_id="identity-a", predicates=("city",)
        )
        assert len(deleted.fact_ids) == 1
        assert deleted.source_message_ids == (request.source_message_id,)
        assert (
            await forget.delete_candidates(
                tenant_id=tenant_id, subject_identity_id="identity-a", predicates=("city",)
            )
            == 1
        )
        resumed = await forget.delete_facts(
            tenant_id=tenant_id, subject_identity_id="identity-a", predicates=("city",)
        )
        assert resumed.source_message_ids == (request.source_message_id,)
    finally:
        replay_llm.release.set()
        outcome = await asyncio.wait_for(observation, timeout=5)
    assert outcome.error is None and outcome.source_blocked

    async with factory() as session:
        fact = await session.scalar(
            select(FactRecordRow.fact_id).where(FactRecordRow.tenant_id == tenant_id)
        )
        candidate = await session.scalar(
            select(MemoryCandidateRow.candidate_id).where(MemoryCandidateRow.tenant_id == tenant_id)
        )
    assert fact is None
    assert candidate is None


async def test_fenced_source_is_not_rendered_even_if_a_stale_row_remains(
    repository: tuple[SqlFactRepository, async_sessionmaker[AsyncSession], str],
) -> None:
    facts, factory, tenant_id = repository
    llm = PausedLlm()
    llm.release.set()
    extractor, request = await prepare_extractor(facts, factory, tenant_id, llm)
    assert (await extractor.observe(request)).accepted == 1
    async with factory() as session:
        session.add(
            MemorySourceInvalidationRow(
                tenant_id=tenant_id,
                source_message_id=request.source_message_id,
                subject_identity_id="identity-a",
                correction_message_id="correction-a",
                reason_code="corrected",
                invalidated_at=datetime(2026, 11, 2, tzinfo=UTC),
            )
        )
        await session.commit()
    ledger = await facts.load_ledger(tenant_id=tenant_id, subject_identity_id="identity-a")
    assert "成都" not in render_facts(ledger.facts)


async def test_source_invalidation_is_tenant_scoped_and_replay_safe(
    repository: tuple[SqlFactRepository, async_sessionmaker[AsyncSession], str],
) -> None:
    facts, factory, tenant_id = repository
    source_id = "same-message-id"
    other_tenant_id = f"{tenant_id}-other"
    async with factory() as session:
        session.add_all(
            [
                MemoryCandidateRow(
                    candidate_id=f"candidate-{tenant_id}",
                    tenant_id=tenant_id,
                    workspace_id=None,
                    subject_identity_id="identity-a",
                    predicate="interest",
                    value="摄影",
                    source_kind="message",
                    trust_level=2,
                    stated_by_identity_id="identity-a",
                    source_message_id=source_id,
                    source_ref="conversation-a",
                    text_snippet="我喜欢摄影",
                    occurred_at=datetime(2026, 11, 1, tzinfo=UTC),
                    validation_status=ValidationStatus.ACCEPTED.value,
                    validation_reasons=[],
                    validated_at=datetime(2026, 11, 1, tzinfo=UTC),
                    resulting_fact_id=None,
                ),
                MemoryCandidateRow(
                    candidate_id=f"other-tenant-{tenant_id}",
                    tenant_id=other_tenant_id,
                    workspace_id=None,
                    subject_identity_id="identity-b",
                    predicate="interest",
                    value="摄影",
                    source_kind="message",
                    trust_level=2,
                    stated_by_identity_id="identity-b",
                    source_message_id=source_id,
                    source_ref="conversation-b",
                    text_snippet="我喜欢摄影",
                    occurred_at=datetime(2026, 11, 1, tzinfo=UTC),
                    validation_status=ValidationStatus.ACCEPTED.value,
                    validation_reasons=[],
                    validated_at=datetime(2026, 11, 1, tzinfo=UTC),
                    resulting_fact_id=None,
                ),
            ]
        )
        await session.commit()

    at = datetime(2026, 11, 2, tzinfo=UTC)
    assert (
        await facts.invalidate_source(
            tenant_id=tenant_id,
            subject_identity_id="identity-a",
            source_message_id=source_id,
            correction_message_id="correction-message",
            reason_code="corrected",
            at=at,
        )
        == 0
    )
    assert await facts.is_correction_message(tenant_id=tenant_id, message_id="correction-message")
    assert not await facts.is_correction_message(
        tenant_id=other_tenant_id, message_id="correction-message"
    )

    forgotten_source_id = "forgotten-message"
    async with factory() as session:
        session.add(
            MemoryCandidateRow(
                candidate_id=f"forgotten-candidate-{tenant_id}",
                tenant_id=tenant_id,
                workspace_id=None,
                subject_identity_id="identity-a",
                predicate="city",
                value="成都",
                source_kind="message",
                trust_level=2,
                stated_by_identity_id="identity-a",
                source_message_id=forgotten_source_id,
                source_ref="conversation-a",
                text_snippet="我在成都",
                occurred_at=datetime(2026, 11, 1, tzinfo=UTC),
                validation_status=ValidationStatus.ACCEPTED.value,
                validation_reasons=[],
                validated_at=datetime(2026, 11, 1, tzinfo=UTC),
                resulting_fact_id=None,
            )
        )
        await session.commit()

    deleted = await SqlForgetStore(factory, source_fence=knowledge_only_fence).delete_candidates(
        tenant_id=tenant_id,
        subject_identity_id="identity-a",
        predicates=("city",),
    )
    assert deleted == 1
    async with factory() as session:
        forgotten_reason = await session.scalar(
            select(MemorySourceInvalidationRow.reason_code).where(
                MemorySourceInvalidationRow.tenant_id == tenant_id,
                MemorySourceInvalidationRow.source_message_id == forgotten_source_id,
            )
        )
    assert forgotten_reason == "forgotten"
    assert await facts.source_invalidated(tenant_id=tenant_id, source_message_id=source_id)
    assert not await facts.source_invalidated(
        tenant_id=other_tenant_id, source_message_id=source_id
    )
    async with factory() as session:
        invalidated = await session.scalar(
            select(MemoryCandidateRow.validation_status).where(
                MemoryCandidateRow.tenant_id == tenant_id,
                MemoryCandidateRow.source_message_id == source_id,
            )
        )
        other_tenant = await session.scalar(
            select(MemoryCandidateRow.validation_status).where(
                MemoryCandidateRow.tenant_id == other_tenant_id,
                MemoryCandidateRow.source_message_id == source_id,
            )
        )
    assert invalidated == ValidationStatus.INVALIDATED.value
    assert other_tenant == ValidationStatus.ACCEPTED.value
    assert (
        await facts.invalidate_source(
            tenant_id=tenant_id,
            subject_identity_id="identity-a",
            source_message_id=source_id,
            correction_message_id="correction-message",
            reason_code="corrected",
            at=at,
        )
        == 0
    )
