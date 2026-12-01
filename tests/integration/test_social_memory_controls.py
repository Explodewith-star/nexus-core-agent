"""Native PostgreSQL checks for scoped social memory and owner controls."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TypedDict
from uuid import uuid4

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.bootstrap.container import _make_response_source_validity
from nexus.modules.conversation.application.knowledge import KnowledgeConfig, KnowledgeService
from nexus.modules.conversation.application.ports import PendingMessage
from nexus.modules.conversation.domain.episode import Episode, EpisodeCategory, EpisodeVisibility
from nexus.modules.conversation.domain.knowledge import (
    Consent,
    KnowledgeEntry,
    KnowledgeKind,
    LockState,
    Sensitivity,
    SensitivitySource,
)
from nexus.modules.conversation.domain.value_objects import ConversationKind, IncomingMessage
from nexus.modules.conversation.infrastructure.episode_memory import SqlEpisodeStore
from nexus.modules.conversation.infrastructure.knowledge import (
    SqlAgentKnowledgeRepository,
    SqlPendingTeachingStore,
)
from nexus.modules.conversation.infrastructure.models import (
    AgentKnowledgeRow,
    ConversationRow,
    MessageRow,
)
from nexus.modules.conversation.infrastructure.repositories import (
    SqlMemoryLearningPolicyStore,
    SqlMessageRepository,
)
from nexus.modules.identity.api import build_resolve_identity
from nexus.modules.identity.infrastructure.models import ChannelIdentityRow
from nexus.modules.knowledge.api import FactAudience, build_conversation_memory
from nexus.modules.knowledge.infrastructure.models import FactRecordRow, MemoryCandidateRow
from nexus.shared.application.llm import LlmRequest, LlmResponse
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 1, 5, tzinfo=UTC)
INSTANCE = "test-instance"
ACTOR = "same-external-id"
CHANNEL = "test"
Factory = async_sessionmaker[AsyncSession]


class FactScope(TypedDict):
    tenant_id: str
    channel_type: str
    channel_instance_id: str
    channel_user_id: str


class UnusedLlm:
    async def complete(self, request: LlmRequest) -> LlmResponse:
        raise AssertionError("Owner operations do not invoke the model")


@pytest.fixture
async def workspace() -> AsyncIterator[tuple[Factory, str]]:
    tenant = f"social-control-{uuid4().hex}"
    engine = create_engine(get_settings().database_url)
    factory = create_session_factory(engine)
    try:
        async with factory.begin() as session:
            session.add_all(
                ConversationRow(
                    tenant_id=tenant,
                    conversation_id=f"{tenant}:{name}",
                    title=name,
                    channel_type=CHANNEL,
                    channel_instance_id=instance,
                    kind=kind,
                )
                for name, kind, instance in (
                    ("room", "group", INSTANCE),
                    ("other", "group", INSTANCE),
                    ("private", "direct", INSTANCE),
                    ("outside", "group", "different-instance"),
                )
            )
        yield factory, tenant
    finally:
        async with factory.begin() as session:
            for table in (MemoryCandidateRow, FactRecordRow, AgentKnowledgeRow, ChannelIdentityRow):
                await session.execute(delete(table).where(table.tenant_id == tenant))
            await session.execute(
                delete(ConversationRow).where(ConversationRow.tenant_id == tenant)
            )
        await engine.dispose()


async def message(
    factory: Factory,
    tenant: str,
    name: str,
    *,
    room: str = "room",
    actor: str = ACTOR,
    second: int = 0,
    honor_group_learning: bool = False,
    group_learning_choice: bool | None = None,
) -> str:
    message_id = f"{tenant}:{name}"
    async with factory.begin() as session:
        await SqlMessageRepository(session).add(
            f"{tenant}:{room}",
            IncomingMessage(
                message_id=message_id,
                sender_channel_user_id=actor,
                occurred_at=NOW + timedelta(seconds=second),
                channel_sequence=second,
            ),
            {"parts": [{"type": "text", "text": f"样本 {name}"}]},
            memory_learning_blocked=group_learning_choice is not None,
            honor_group_learning=honor_group_learning,
            group_learning_choice=group_learning_choice,
        )
    return message_id


async def test_group_learning_choice_is_scoped_and_durable(workspace: tuple[Factory, str]) -> None:
    factory, tenant = workspace
    room = f"{tenant}:room"
    before = await message(factory, tenant, "before", honor_group_learning=True)
    pause = await message(
        factory, tenant, "pause", second=1, honor_group_learning=True, group_learning_choice=False
    )
    during = await message(factory, tenant, "during", second=2, honor_group_learning=True)
    other_sender = await message(
        factory, tenant, "other-sender", actor="another-member", honor_group_learning=True
    )
    other_room = await message(
        factory, tenant, "other-room", room="other", honor_group_learning=True
    )

    policy = SqlMemoryLearningPolicyStore(factory, enforce_group_preferences=True)
    assert not await policy.group_learning_enabled(room, ACTOR)
    assert await policy.blocked(
        conversation_id=room, message_ids=(before, during, other_sender)
    ) == {before, during}
    assert not await policy.blocked(conversation_id=f"{tenant}:other", message_ids=(other_room,))
    async with factory.begin() as session:
        await session.execute(delete(MessageRow).where(MessageRow.message_id == pause))
    assert not await policy.group_learning_enabled(room, ACTOR)
    await message(
        factory, tenant, "resume", second=3, honor_group_learning=True, group_learning_choice=True
    )
    late = await message(factory, tenant, "late", second=2, honor_group_learning=True)
    resumed = await message(factory, tenant, "resumed", second=4, honor_group_learning=True)
    restarted = SqlMemoryLearningPolicyStore(factory, enforce_group_preferences=True)
    assert await restarted.group_learning_enabled(room, ACTOR)
    assert await restarted.blocked(conversation_id=room, message_ids=(during, late, resumed)) == {
        during,
        late,
    }


async def test_fact_scope_replacement_and_replay_preserve_sibling_facts(
    workspace: tuple[Factory, str],
) -> None:
    factory, tenant = workspace
    policy = SqlMemoryLearningPolicyStore(factory)
    memory = build_conversation_memory(
        factory,
        identity=build_resolve_identity(factory),
        llm=UnusedLlm(),
        fact_source_conversations=policy.source_conversations,
        source_learning_gate=policy.source_allows_learning,
        raw_source_suppression=policy.suppress_raw_sources,
    )
    origin = await message(factory, tenant, "facts")
    private = await message(factory, tenant, "private-source", room="private")
    common: FactScope = {
        "tenant_id": tenant,
        "channel_type": CHANNEL,
        "channel_instance_id": INSTANCE,
        "channel_user_id": ACTOR,
    }
    for game, rank in (("英雄联盟", "白金"), ("永劫无间", "无间修罗")):
        assert await memory.record_fact(
            **common,
            conversation_id=f"{tenant}:room",
            predicate="game_rank",
            scope=game,
            value=rank,
            at=NOW,
            source_message_id=origin,
            evidence_text=f"我的{game}段位是{rank}",
        )
    assert await memory.record_fact(
        **common,
        conversation_id=f"{tenant}:private",
        predicate="occupation",
        scope="",
        value="医生",
        at=NOW,
        source_message_id=private,
        evidence_text="我是医生",
    )
    audience = FactAudience(
        conversation_id=f"{tenant}:room",
        requester_channel_user_id="another-member",
        direct=False,
        cross_session_enabled=True,
    )
    visible = await memory.facts_for(**common, seen_at=NOW, audience=audience)
    assert {(row.scope, row.value) for row in visible} == {
        ("英雄联盟", "白金"),
        ("永劫无间", "无间修罗"),
    }
    assert not await memory.facts_for(
        **common, seen_at=NOW, audience=replace(audience, conversation_id=f"{tenant}:outside")
    )

    selection = next(row for row in visible if row.scope == "英雄联盟")
    sibling = next(row for row in visible if row.scope == "永劫无间")
    edit_source = await message(factory, tenant, "correction", room="private", second=1)
    edit = {
        "conversation_id": f"{tenant}:private",
        "source_message_id": edit_source,
        "fact_id": selection.fact_id,
    }
    now = NOW + timedelta(seconds=1)
    assert await memory.manage_owned_fact(**common, **edit, at=now, value="钻石")
    assert await memory.manage_owned_fact(**common, **edit, at=now, value="钻石")
    assert not await memory.manage_owned_fact(**common, **edit, at=now, value="王者")
    outbound = _make_response_source_validity(factory, require_specific_grants=True)
    target = await message(factory, tenant, "group-request", actor="another-member", second=2)
    outbound_scope = (tenant, f"{tenant}:room", INSTANCE, target)
    assert not await outbound(*outbound_scope, (f"fact:{selection.fact_id}",))
    assert not await outbound(*outbound_scope, (f"msg:{origin}",))
    assert await outbound(*outbound_scope, (f"fact:{sibling.fact_id}",))
    group_facts = await memory.facts_for(**common, seen_at=now, audience=audience)
    assert [row.fact_id for row in group_facts] == [sibling.fact_id]
    assert not await memory.record_fact(
        **common,
        conversation_id=f"{tenant}:room",
        predicate="game_rank",
        scope="英雄联盟",
        value="白金",
        at=now,
        source_message_id=origin,
        evidence_text="我的英雄联盟段位是白金",
    )
    rows = await memory.facts_for(**common, seen_at=now)
    assert {(row.scope, row.value) for row in rows} == {
        ("英雄联盟", "钻石"),
        ("永劫无间", "无间修罗"),
        ("", "医生"),
    }
    retained = next(row for row in rows if row.scope == "永劫无间")
    assert await memory.manage_owned_fact(
        **common,
        conversation_id=f"{tenant}:private",
        source_message_id=edit_source,
        fact_id=retained.fact_id,
        at=now,
    )
    rows = await memory.facts_for(**common, seen_at=now)
    assert {(row.scope, row.value) for row in rows} == {("英雄联盟", "钻石"), ("", "医生")}


async def test_teaching_grant_expires_and_revokes_pending_delivery(
    workspace: tuple[Factory, str],
) -> None:
    factory, tenant = workspace
    original = await message(factory, tenant, "original", room="private")
    await message(factory, tenant, "member")
    repo = SqlAgentKnowledgeRepository(factory)
    entry = KnowledgeEntry(
        tenant_id=tenant,
        channel_instance_id=INSTANCE,
        agent_id="agent",
        knowledge_id=f"quote-{uuid4().hex}",
        topic="测试语录",
        kind=KnowledgeKind.QUOTE,
        body="合成语录正文",
        sensitivity=Sensitivity.PUBLIC,
        sensitivity_source=SensitivitySource.RULE,
        lock_state=LockState.OPEN,
        consent=Consent.PENDING,
        taught_by=ACTOR,
        source_message_id=original,
        source_conversation_id=f"{tenant}:private",
        version=1,
        valid_from=NOW,
    )
    await repo.supersede_and_add(entry)
    audience = f"{tenant}:room"
    target = await message(factory, tenant, "room-request", actor="another-member")
    item = PendingMessage(
        tenant_id=tenant,
        workspace_id=None,
        channel_type=CHANNEL,
        channel_instance_id=INSTANCE,
        conversation_id=f"{tenant}:private",
        conversation_kind=ConversationKind.DIRECT,
        message_id="grant",
        sender_channel_user_id=ACTOR,
        occurred_at=NOW,
        content={},
    )

    async def sources(at: datetime) -> tuple[str, ...] | None:
        async with factory() as session:
            return await repo.outbound_sources(
                session,
                tenant_id=tenant,
                channel_instance_id=INSTANCE,
                conversation_id=audience,
                requester="another-member",
                direct=False,
                now=at,
                knowledge_ids={entry.knowledge_id},
                require_specific_grants=True,
            )

    expires = NOW + timedelta(days=1)

    class TestClock:
        def now(self) -> datetime:
            return NOW

    outbound = _make_response_source_validity(
        factory, require_specific_grants=True, clock=TestClock()
    )
    outbound_scope = (tenant, audience, INSTANCE, target, (f"knowledge:{entry.knowledge_id}",))

    async def grant(message: PendingMessage, *, until: datetime | None = expires) -> bool:
        return await repo.set_owned_grant(
            message,
            agent_id="agent",
            knowledge_id=entry.knowledge_id,
            audience_conversation_id=audience,
            expires_at=until,
        )

    assert await sources(NOW) is None
    assert not await outbound(*outbound_scope)
    assert not await grant(replace(item, sender_channel_user_id="another-member"))
    assert await grant(item)
    assert await sources(NOW) == (original,)
    assert await outbound(*outbound_scope)
    assert await sources(expires) is None
    revoke = replace(item, message_id="revoke", occurred_at=NOW + timedelta(seconds=2))
    assert await grant(revoke, until=None)
    assert await grant(item)
    assert await sources(revoke.occurred_at) is None
    assert not await outbound(*outbound_scope)


async def test_teaching_confirmation_is_private_scoped_and_expires(
    workspace: tuple[Factory, str],
) -> None:
    factory, tenant = workspace
    original = await message(factory, tenant, "original", room="private")
    repo = SqlAgentKnowledgeRepository(factory)
    service = KnowledgeService(
        repo,
        agent_id="agent",
        forbidden=lambda _: False,
        config=KnowledgeConfig(enabled=True, require_specific_grants=True),
    )
    audience = f"{tenant}:room"
    original_conversation = f"{tenant}:private"
    other_audience = f"{tenant}:other"
    entry = KnowledgeEntry(
        tenant_id=tenant,
        channel_instance_id=INSTANCE,
        agent_id="agent",
        knowledge_id=f"quote-{uuid4().hex}",
        topic="合成工作安排",
        kind=KnowledgeKind.FACT,
        body="独立样本正文",
        sensitivity=Sensitivity.INTERNAL,
        sensitivity_source=SensitivitySource.RULE,
        lock_state=LockState.CONFIRM,
        consent=Consent.PENDING,
        taught_by=ACTOR,
        source_message_id=original,
        source_conversation_id=original_conversation,
        version=1,
        valid_from=NOW,
    )
    await repo.supersede_and_add(entry)
    initial = PendingMessage(
        tenant_id=tenant,
        workspace_id=None,
        channel_type=CHANNEL,
        channel_instance_id=INSTANCE,
        conversation_id=audience,
        conversation_kind=ConversationKind.GROUP,
        message_id=await message(factory, tenant, "ask"),
        sender_channel_user_id=ACTOR,
        occurred_at=NOW,
        content={},
    )
    private = replace(
        initial,
        conversation_id=original_conversation,
        conversation_kind=ConversationKind.DIRECT,
        message_id="private-turn",
    )

    async def ask(item: PendingMessage) -> str:
        async def request(knowledge_id: str) -> None:
            await repo.request_owned_confirmation(
                item, agent_id="agent", knowledge_id=knowledge_id, now=NOW
            )

        return await service.block(
            tenant_id=item.tenant_id,
            channel_instance_id=item.channel_instance_id,
            conversation_id=item.conversation_id,
            sender_channel_user_id=item.sender_channel_user_id,
            text="合成工作安排还记得吗？",
            direct=False,
            now=NOW,
            request_confirmation=request,
        )

    async def pending(item: PendingMessage, *, remind: bool) -> tuple[str, str] | None:
        return await repo.pending_owned_confirmation(item, agent_id="agent", now=NOW, remind=remind)

    another_user = replace(
        initial,
        message_id=await message(factory, tenant, "someone-else-asks", actor="another-member"),
        sender_channel_user_id="another-member",
    )
    unauthorized = await ask(another_user)
    assert entry.body not in unauthorized
    assert await pending(private, remind=False) is None
    assert await ask(initial) == unauthorized
    assert await pending(initial, remind=False) is None
    assert (
        await pending(replace(private, sender_channel_user_id="another-member"), remind=False)
        is None
    )
    assert await pending(private, remind=True) == (entry.knowledge_id, audience)
    assert await pending(private, remind=True) == (entry.knowledge_id, audience)
    assert await pending(replace(private, message_id="next-turn"), remind=True) is None
    assert await pending(private, remind=False) == (entry.knowledge_id, audience)

    async def decide(item: PendingMessage, target: str, *, approve: bool, at: datetime) -> bool:
        return await repo.set_owned_grant(
            item,
            agent_id="agent",
            knowledge_id=entry.knowledge_id,
            audience_conversation_id=target,
            expires_at=item.occurred_at + timedelta(days=7) if approve else None,
            confirmation_at=at,
        )

    assert not await decide(initial, audience, approve=True, at=NOW)
    assert not await decide(private, other_audience, approve=True, at=NOW)
    assert await decide(private, audience, approve=True, at=NOW)
    assert await decide(private, audience, approve=True, at=NOW)
    assert entry.body in await ask(another_user)
    assert await pending(private, remind=False) is None

    other = replace(
        initial,
        conversation_id=other_audience,
        message_id=await message(factory, tenant, "other-ask", room="other"),
    )
    assert await ask(other) == unauthorized
    expiry = NOW + timedelta(days=1)
    later = replace(private, message_id="another-decision", occurred_at=expiry)
    assert not await decide(later, other_audience, approve=True, at=expiry)
    assert (
        await repo.pending_owned_confirmation(later, agent_id="agent", now=expiry, remind=False)
        is None
    )
    denial = replace(private, message_id="decline")
    assert await decide(denial, other_audience, approve=False, at=NOW)
    assert await ask(other) == unauthorized
    assert await pending(private, remind=False) is None


async def test_multiple_pending_instructions_require_a_reference(
    workspace: tuple[Factory, str],
) -> None:
    factory, tenant = workspace
    intents = SqlPendingTeachingStore(factory, agent_id="agent", verify_sources=True)
    conversation = f"{tenant}:private"
    scope = (tenant, INSTANCE, conversation, ACTOR)
    for second, label in enumerate(("first", "second")):
        source = await message(factory, tenant, label, room="private", second=second)
        await intents.begin(
            scope,
            kind=KnowledgeKind.QUOTE,
            message_id=source,
            opened_at=NOW + timedelta(seconds=second),
            expires_at=NOW + timedelta(minutes=2),
        )
    at = NOW + timedelta(seconds=2)
    assert await intents.pending(scope, at=at) is None
    assert await intents.pending(scope, at=at, instruction_id=f"{tenant}:first") == (
        KnowledgeKind.QUOTE,
        f"{tenant}:first",
    )


async def test_own_episode_withdrawal_only_removes_selected_object(
    workspace: tuple[Factory, str],
) -> None:
    factory, tenant = workspace
    identity = await build_resolve_identity(factory).resolve(
        tenant_id=tenant,
        channel_type=CHANNEL,
        channel_instance_id=INSTANCE,
        channel_user_id=ACTOR,
        seen_at=NOW,
    )
    conversation = f"{tenant}:private"
    store = SqlEpisodeStore(factory, agent_channel_user_id="agent")
    saved: list[Episode] = []
    for name in ("first-episode", "second-episode"):
        source_id = await message(factory, tenant, name, room="private")
        episode = Episode(
            episode_id=f"ep-{uuid4().hex}",
            tenant_id=tenant,
            channel_type=CHANNEL,
            channel_instance_id=INSTANCE,
            subject_identity_id=identity,
            subject_channel_user_id=ACTOR,
            conversation_id=conversation,
            source_message_id=source_id,
            context_message_id=None,
            category=EpisodeCategory.LEISURE,
            quote=f"样本 {name}",
            context_quote="",
            event_date=NOW.date(),
            occurred_at=NOW,
            last_confirmed_at=NOW,
            confirmations=1,
            visibility=EpisodeVisibility.PRIVATE,
        )
        await store.save(episode, now=NOW)
        saved.append(episode)
    viewer = PendingMessage(
        tenant_id=tenant,
        workspace_id=None,
        channel_type=CHANNEL,
        channel_instance_id=INSTANCE,
        conversation_id=conversation,
        conversation_kind=ConversationKind.DIRECT,
        message_id="list",
        sender_channel_user_id=ACTOR,
        occurred_at=NOW + timedelta(seconds=1),
        content={},
    )
    assert len(await store.owned_page(viewer, offset=0, limit=3)) == 2
    assert not await store.withdraw_owned(
        replace(viewer, sender_channel_user_id="another-member"), episode_id=saved[0].episode_id
    )
    assert await store.withdraw_owned(viewer, episode_id=saved[0].episode_id)
    await store.save(saved[0], now=NOW)
    remaining = await store.owned_page(viewer, offset=0, limit=3)
    assert len(remaining) == 1 and saved[1].episode_id in remaining[0]
