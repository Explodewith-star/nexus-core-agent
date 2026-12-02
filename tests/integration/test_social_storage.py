"""True source/FK/transaction/tenant/delivery regressions; disposable PostgreSQL only."""

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.bootstrap.observability import ObservabilityService
from nexus.modules.conversation.application.ports import HistoryCursor
from nexus.modules.conversation.application.social import SocialContext
from nexus.modules.conversation.domain.social import SocialScope
from nexus.modules.conversation.infrastructure.encounters import SqlPersonEncounterRepository
from nexus.modules.conversation.infrastructure.models import (
    AgentReflectionRow,
    ConversationRow,
    EpisodeRow,
    EpisodeSourceRow,
    MessageRow,
    RelationshipStateRow,
    SocialDeliveryRow,
    SocialNameRow,
    SocialRelationshipRow,
)
from nexus.modules.conversation.infrastructure.repositories import SqlConversationHistoryQuery
from nexus.modules.conversation.infrastructure.social import SqlSocialForgetter, SqlSocialRepository
from nexus.modules.knowledge.infrastructure.models import EmbeddingRow
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration
Factory = async_sessionmaker[AsyncSession]
NOW = datetime(2026, 11, 1, 12, tzinfo=UTC)
SCOPE = SocialScope(
    tenant_id="social-integration",
    channel_type="wechat",
    channel_instance_id="i1",
    agent_id="agent",
    user_id="u1",
    conversation_id="social-direct",
    direct=True,
)


@pytest.fixture
async def factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    url = get_settings().database_url
    if str(make_url(url).database) != "nexus_social_verify_4770":
        pytest.skip(
            "Social integration tests require the disposable nexus_social_verify_4770 database"
        )
    engine = create_engine(url)
    factory = create_session_factory(engine)
    async with factory() as session:
        await session.execute(delete(SocialRelationshipRow))
        await session.execute(delete(RelationshipStateRow))
        await session.execute(delete(AgentReflectionRow))
        await session.execute(
            delete(EmbeddingRow).where(
                EmbeddingRow.tenant_id.in_((SCOPE.tenant_id, "other-tenant"))
            )
        )
        await session.execute(
            delete(ConversationRow).where(ConversationRow.conversation_id.like("social-%"))
        )
        await session.commit()
        for id_, kind, instance, tenant in (
            ("social-direct", "direct", "i1", SCOPE.tenant_id),
            ("social-direct2", "direct", "i1", SCOPE.tenant_id),
            ("social-group", "group", "i1", SCOPE.tenant_id),
            ("social-group2", "group", "i1", SCOPE.tenant_id),
            ("social-other-instance", "group", "i2", SCOPE.tenant_id),
            ("social-other-tenant", "direct", "i1", "other-tenant"),
        ):
            session.add(
                ConversationRow(
                    conversation_id=id_,
                    tenant_id=tenant,
                    channel_type="wechat",
                    channel_instance_id=instance,
                    kind=kind,
                )
            )
        await session.commit()
    try:
        yield factory
    finally:
        await engine.dispose()


def content(body: str) -> dict[str, object]:
    return {"parts": [{"type": "text", "text": body}]}


async def seed(
    factory: async_sessionmaker[AsyncSession],
    *,
    id_: str = "social-m1",
    body: str = "叫我阿林",
    sender: str = "u1",
    at: datetime = NOW,
    conversation: str = SCOPE.conversation_id,
    sequence: int = 1,
) -> None:
    async with factory() as session:
        session.add(
            MessageRow(
                message_id=id_,
                conversation_id=conversation,
                sender_channel_user_id=sender,
                content=content(body),
                occurred_at=at,
                channel_sequence=sequence,
            )
        )
        await session.commit()


async def load(
    factory: async_sessionmaker[AsyncSession],
    *,
    scope: SocialScope = SCOPE,
    ids: tuple[str, ...] = ("social-m1",),
    at: datetime = NOW,
) -> SocialContext:
    async with factory() as session:
        result = await SqlSocialRepository(session).context(scope, message_ids=ids, at=at)
        await session.commit()
        return result


async def queue(
    factory: async_sessionmaker[AsyncSession],
    *,
    parts: tuple[str, ...] = ("收到",),
    scope: SocialScope = SCOPE,
    response_id: str = "social-response-1",
    at: datetime = NOW,
) -> None:
    async with factory() as session:
        await SqlSocialRepository(session).queue(
            scope,
            response_id=response_id,
            source_message_id="social-m1",
            parts=parts,
            appraisal="pleased",
            queued_at=at,
        )
        await session.commit()


async def confirm(
    factory: async_sessionmaker[AsyncSession],
    *,
    id_: str,
    body: str,
    at: datetime = NOW + timedelta(seconds=5),
    scope: SocialScope = SCOPE,
) -> None:
    async with factory() as session:
        await SqlSocialRepository(session).confirm(
            tenant_id=scope.tenant_id,
            channel_type=scope.channel_type,
            channel_instance_id=scope.channel_instance_id,
            agent_id=scope.agent_id,
            conversation_id=scope.conversation_id,
            message_id=id_,
            occurred_at=at,
            content=content(body),
        )
        await session.commit()


async def test_private_names_do_not_leak_into_group(factory: Factory) -> None:
    await seed(factory)
    private = await load(factory)
    assert "阿林" in private.text and private.evidence_ref == "msg:social-m1"
    direct2 = await load(factory, scope=replace(SCOPE, conversation_id="social-direct2"), ids=())
    assert "阿林" in direct2.text and direct2.evidence_ref == "doc:scoped-accepted-name"
    for group in ("social-group", "social-group2"):
        public = await load(
            factory, scope=replace(SCOPE, conversation_id=group, direct=False), ids=()
        )
        assert "阿林" not in public.text


async def test_group_name_is_local_and_same_second_revocation_wins(factory: Factory) -> None:
    scope = replace(SCOPE, conversation_id="social-group", direct=False)
    await seed(factory, conversation=scope.conversation_id)
    assert "阿林" in (await load(factory, scope=scope)).text
    await seed(
        factory,
        id_="social-revoke",
        body="别这样叫我",
        sequence=2,
        conversation=scope.conversation_id,
    )
    assert "撤回" in (await load(factory, scope=scope, ids=("social-revoke",))).text
    assert "阿林" not in (await load(factory, scope=scope, ids=("social-revoke",))).text
    # Earlier cursor must not see a future same-second revocation.
    earlier = await load(factory, scope=scope, ids=("social-m1",))
    assert "阿林" in earlier.text
    other = await load(factory, scope=replace(scope, conversation_id="social-group2"), ids=())
    assert "阿林" not in other.text


@pytest.mark.parametrize(
    "scope",
    [
        replace(SCOPE, user_id="u2"),
        replace(SCOPE, tenant_id="other-tenant"),
        replace(SCOPE, channel_instance_id="i2"),
        replace(SCOPE, channel_type="bilibili"),
    ],
)
async def test_scoped_source_cannot_be_forged(factory: Factory, scope: SocialScope) -> None:
    await seed(factory)
    with pytest.raises(InvalidValueError):
        await load(factory, scope=scope)


async def test_proposal_requires_real_agent_question_and_same_sender(factory: Factory) -> None:
    await seed(
        factory,
        id_="social-question",
        body="可以叫你阿林吗？",
        sender="agent",
        at=NOW - timedelta(seconds=1),
    )
    await seed(factory, body="可以")
    assert "阿林" in (await load(factory)).text


async def test_group_relationship_rebuild_counts_only_this_groups_confirmed_turns(
    factory: Factory,
) -> None:
    scope = replace(SCOPE, conversation_id="social-group", direct=False)
    await seed(factory, body="桌游想玩哪个", conversation=scope.conversation_id)
    for index, elapsed in enumerate((0, 35, 370)):
        at = NOW + timedelta(seconds=elapsed)
        text_reply = f"一起聊桌游-{index}"
        ack_at = at + timedelta(seconds=2)
        await queue(factory, scope=scope, at=at, parts=(text_reply,), response_id=f"group-r{index}")
        await seed(
            factory,
            conversation=scope.conversation_id,
            at=ack_at,
            id_=f"actual-{index}",
            sender=scope.agent_id,
            body=text_reply,
        )
        await confirm(factory, scope=scope, at=ack_at, id_=f"actual-{index}", body=text_reply)
    await queue(
        factory,
        scope=scope,
        response_id="group-pending",
        at=NOW + timedelta(minutes=8),
        parts=("待发送",),
    )
    repo = SqlPersonEncounterRepository(factory)
    args = {"tenant_id": scope.tenant_id, "channel_instance_id": scope.channel_instance_id}
    result = await repo.group_interactions(
        **args,
        conversation_id=scope.conversation_id,
        agent_id=scope.agent_id,
        now=NOW + timedelta(minutes=10),
    )
    assert result[scope.user_id].relationship.interaction_count == 2
    assert result[scope.user_id].topic == "桌游"
    assert result[scope.user_id].source_id == "social-m1"
    assert (
        await repo.group_interactions(
            **args,
            conversation_id="social-group2",
            agent_id=scope.agent_id,
            now=NOW + timedelta(minutes=10),
        )
        == {}
    )


async def test_unconfirmed_delivery_does_not_advance_relationship(factory: Factory) -> None:
    await seed(factory)
    await queue(factory)
    assert (await load(factory)).relationship.interaction_count == 0
    async with factory() as session:
        row = await session.get(SocialDeliveryRow, "social-response-1")
        assert row is not None and row.status == "pending" and row.received_ids == []


async def test_delivery_matches_platform_newline_normalization(factory: Factory) -> None:
    await seed(factory)
    await queue(factory, parts=("收到\r\n继续聊",))
    await seed(
        factory,
        id_="social-newline-self",
        sender="agent",
        body="收到\n继续聊",
        at=NOW + timedelta(seconds=5),
    )
    await confirm(factory, id_="social-newline-self", body="收到\n继续聊")
    assert (await load(factory, at=NOW + timedelta(seconds=6))).relationship.interaction_count == 1


async def test_multipart_confirmation_is_atomic_idempotent_and_not_a_burst_farm(
    factory: Factory,
) -> None:
    await seed(factory)
    await queue(factory, parts=("收到", "我记住了"))
    first = NOW + timedelta(seconds=5)
    await seed(factory, id_="social-self1", body="收到", sender="agent", at=first)
    await confirm(factory, id_="social-self1", body="收到", at=first)
    assert (await load(factory, ids=(), at=first)).relationship.interaction_count == 0
    second = first + timedelta(seconds=1)
    await seed(factory, id_="social-self2", body="我记住了", sender="agent", at=second)
    await confirm(factory, id_="social-self2", body="我记住了", at=second)
    await confirm(factory, id_="social-self2", body="我记住了", at=second)
    assert (await load(factory, ids=(), at=second)).relationship.interaction_count == 1
    async with factory() as session:
        delivery = await session.get(SocialDeliveryRow, "social-response-1")
        assert delivery is not None and delivery.status == "delivered"
        assert delivery.expected_parts == [] and len(delivery.received_ids) == 2
    await queue(factory, response_id="social-response-2", at=second)
    third = second + timedelta(seconds=5)
    await seed(factory, id_="social-self3", body="收到", sender="agent", at=third)
    await confirm(factory, id_="social-self3", body="收到", at=third)
    assert (await load(factory, ids=(), at=third)).relationship.interaction_count == 1


async def test_delivery_requires_own_real_scoped_source(factory: Factory) -> None:
    await seed(factory)
    await queue(factory)
    at = NOW + timedelta(seconds=5)
    await seed(factory, id_="social-pretend", body="收到", sender="u1", at=at)
    with pytest.raises(InvalidValueError):
        await confirm(factory, id_="social-pretend", body="收到", at=at)
    await seed(factory, id_="social-self", body="收到", sender="agent", at=at)
    with pytest.raises(InvalidValueError):
        await confirm(
            factory,
            id_="social-self",
            body="收到",
            at=at,
            scope=replace(SCOPE, channel_instance_id="i2"),
        )
    assert (await load(factory)).relationship.interaction_count == 0


async def test_transaction_rollback_does_not_leave_names_or_pending_delivery(
    factory: Factory,
) -> None:
    await seed(factory)
    async with factory() as session:
        store = SqlSocialRepository(session)
        await store.context(SCOPE, message_ids=("social-m1",), at=NOW)
        await store.queue(
            SCOPE,
            response_id="social-rolled",
            source_message_id="social-m1",
            parts=("收到",),
            appraisal="pleased",
            queued_at=NOW,
        )
        await session.rollback()
    async with factory() as session:
        assert await session.get(SocialNameRow, "social-m1") is None
        assert await session.get(SocialDeliveryRow, "social-rolled") is None


async def test_forgetting_blocks_resurrection_and_pending_confirmation(factory: Factory) -> None:
    await seed(factory)
    await load(factory)
    await queue(factory)

    async def lookup(tenant: str, identity: str) -> tuple[str, str, str]:
        assert tenant == SCOPE.tenant_id and identity == "id-u1"
        return ("wechat", "i1", "u1")

    forget = SqlSocialForgetter(factory, lookup)
    assert (
        await forget.forget(tenant_id=SCOPE.tenant_id, subject_identity_id="id-u1", predicates=())
        == 3
    )
    assert "阿林" not in (await load(factory)).text
    at = NOW + timedelta(seconds=5)
    await seed(factory, id_="social-after-forget", body="收到", sender="agent", at=at)
    await confirm(factory, id_="social-after-forget", body="收到", at=at)
    assert (await load(factory, ids=(), at=at)).relationship.interaction_count == 0


async def test_scoped_familiarity_is_preserved_only_for_its_own_tenant(
    factory: Factory,
) -> None:
    await seed(factory)
    async with factory() as session:
        session.add(
            SocialRelationshipRow(
                tenant_id=SCOPE.tenant_id,
                channel_type=SCOPE.channel_type,
                channel_instance_id=SCOPE.channel_instance_id,
                agent_id="agent",
                user_id="u1",
                familiarity=0.5,
                warmth=0.1,
                attitude=0,
                interaction_count=20,
                last_interaction_at=NOW,
            )
        )
        await session.commit()
    assert (await load(factory)).relationship.interaction_count == 20
    other = await load(
        factory,
        scope=replace(SCOPE, tenant_id="other-tenant", conversation_id="social-other-tenant"),
        ids=(),
    )
    assert other.relationship.interaction_count == 0


async def test_observability_reports_sources_and_confirmations_without_name_values(
    factory: Factory,
) -> None:
    await seed(factory)
    await load(factory)
    await queue(factory)
    stats = await ObservabilityService(factory).stats(tenant_id=SCOPE.tenant_id, days=7)
    assert stats["social"]["name_events"] == 1
    assert stats["social"]["pending_confirmations"] == 1
    trace = await ObservabilityService(factory).trace(message_id="social-m1")
    assert trace["social"]["name_events"][0]["source_message_id"] == "social-m1"
    assert trace["social"]["deliveries"][0]["status"] == "pending"
    assert "阿林" not in str(trace["social"])


async def test_rejecting_another_name_keeps_the_accepted_one(factory: Factory) -> None:
    await seed(factory)
    await load(factory)
    later = NOW + timedelta(seconds=1)
    await seed(factory, id_="social-no-fish", body="别叫我肥鱼", at=later)
    result = await load(factory, ids=("social-no-fish",), at=later)
    assert result.evidence_text.endswith("「阿林」。")
    assert "本人拒绝的称呼：肥鱼" in result.text
    await seed(factory, id_="social-no-alin", body="别叫我阿林", at=later + timedelta(seconds=1))
    stopped = await load(factory, ids=("social-no-alin",), at=later + timedelta(seconds=1))
    assert stopped.evidence_ref == ""


async def test_group_proposal_is_bound_to_its_real_recipient(factory: Factory) -> None:
    group = replace(SCOPE, conversation_id="social-group", direct=False)
    await seed(factory, body="你想怎么叫我？", conversation=group.conversation_id)
    await queue(factory, scope=group, parts=("可以叫你阿林吗？",))
    at = NOW + timedelta(seconds=5)
    await seed(
        factory,
        id_="social-proposal-self",
        body="可以叫你阿林吗？",
        sender="agent",
        at=at,
        conversation=group.conversation_id,
    )
    await confirm(factory, id_="social-proposal-self", body="可以叫你阿林吗？", scope=group, at=at)
    await seed(
        factory,
        id_="social-agree",
        body="可以",
        at=at + timedelta(seconds=1),
        conversation=group.conversation_id,
    )
    assert (
        "阿林"
        in (
            await load(factory, scope=group, ids=("social-agree",), at=at + timedelta(seconds=1))
        ).evidence_text
    )


async def test_reflections_are_scoped_private_guesses_with_expiry(factory: Factory) -> None:
    async with factory() as session:
        for conv, insight, age in (
            ("social-direct", "她猜他最近喜欢慢慢聊天", timedelta(hours=1)),
            ("social-other-tenant", "其他租户的私密印象", timedelta(hours=1)),
            ("social-group", "不应从群里归纳一个人", timedelta(hours=1)),
            ("social-direct", "八天前的过时印象", timedelta(days=8)),
        ):
            session.add(
                AgentReflectionRow(
                    agent_id="agent",
                    scope="person",
                    subject_id="u1",
                    conversation_id=conv,
                    insight=insight,
                    confidence=0.6,
                    created_at=NOW - age,
                )
            )
        await session.commit()
    context = await load(factory, ids=())
    assert [item.insight for item in context.reflections] == ["她猜他最近喜欢慢慢聊天"]
    assert context.evidence_ref == ""
    group = await load(
        factory, scope=replace(SCOPE, conversation_id="social-group", direct=False), ids=()
    )
    assert group.reflections == ()


async def test_pending_confirmation_expires_without_counting_delivery(factory: Factory) -> None:
    await seed(factory)
    await queue(factory)
    await queue(factory, response_id="social-response-later", at=NOW + timedelta(hours=25))
    async with factory() as session:
        old = await session.get(SocialDeliveryRow, "social-response-1")
        assert old is not None and old.status == "expired" and old.expected_parts == []
    assert (
        await load(factory, ids=(), at=NOW + timedelta(hours=25))
    ).relationship.interaction_count == 0


async def test_name_forgetting_removes_vectors_and_old_agent_mentions_without_cross_tenant_deletion(
    factory: Factory,
) -> None:
    await seed(factory)
    await load(factory)
    await seed(
        factory,
        id_="social-old-self",
        body="好的阿林",
        sender="agent",
        at=NOW + timedelta(seconds=1),
    )
    await seed(
        factory, id_="social-other-name", body="叫我阿林", conversation="social-other-tenant"
    )
    async with factory() as session:
        session.add(
            EpisodeRow(
                episode_id="social-name-episode",
                tenant_id=SCOPE.tenant_id,
                channel_type="wechat",
                channel_instance_id="i1",
                subject_identity_id="social-identity",
                subject_channel_user_id="u1",
                conversation_id=SCOPE.conversation_id,
                source_message_id="social-m1",
                category="other",
                quote="叫我阿林",
                context_quote="",
                event_date=NOW.date(),
                occurred_at=NOW,
                last_confirmed_at=NOW,
                confirmations=1,
                visibility="private",
                expires_at=NOW + timedelta(days=30),
            )
        )
        await session.flush()
        session.add(EpisodeSourceRow(message_id="social-m1", episode_id="social-name-episode"))
        for id_, tenant in (
            ("social-m1", SCOPE.tenant_id),
            ("social-old-self", SCOPE.tenant_id),
            ("social-other-name", "other-tenant"),
        ):
            session.add(
                EmbeddingRow(
                    tenant_id=tenant,
                    object_type="message",
                    object_id=id_,
                    model_id="synthetic",
                    model_revision="1",
                    dimension=1024,
                    embedding=[1.0] + [0.0] * 1023,
                    content_hash=id_,
                )
            )
        session.add(
            EmbeddingRow(
                tenant_id=SCOPE.tenant_id,
                object_type="episode",
                object_id="social-name-episode",
                model_id="synthetic",
                model_revision="1",
                dimension=1024,
                embedding=[1.0] + [0.0] * 1023,
                content_hash="social-name-episode",
            )
        )
        await session.commit()

    async def lookup(tenant: str, identity: str) -> tuple[str, str, str]:
        return ("wechat", "i1", "u1")

    await SqlSocialForgetter(factory, lookup).forget(
        tenant_id=SCOPE.tenant_id, subject_identity_id="id-u1", predicates=("nickname",)
    )
    async with factory() as session:
        remaining = (await session.scalars(select(EmbeddingRow.object_id))).all()
        assert remaining == ["social-other-name"]
        assert await session.get(EpisodeRow, "social-name-episode") is None
    history = await SqlConversationHistoryQuery(factory).recent_messages(
        conversation_id=SCOPE.conversation_id,
        cursor=HistoryCursor(
            occurred_at=NOW + timedelta(seconds=5), channel_sequence=999, message_id="social-cursor"
        ),
        limit=20,
    )
    assert history == []


async def test_full_social_forget_cannot_reimport_a_legacy_only_relationship(
    factory: Factory,
) -> None:
    await seed(factory, body="你好")
    await seed(
        factory,
        id_="social-legacy-sentinel",
        sender="u2",
        conversation="social-other-tenant",
        body="你好",
    )
    async with factory() as session:
        session.add(
            RelationshipStateRow(
                agent_id="agent",
                channel_user_id="u1",
                familiarity=0.5,
                warmth=0.1,
                attitude=0,
                interaction_count=20,
                last_interaction_at=NOW,
                updated_at=NOW,
            )
        )
        for id_, tenant in (
            ("social-m1", SCOPE.tenant_id),
            ("social-legacy-sentinel", "other-tenant"),
        ):
            session.add(
                EmbeddingRow(
                    tenant_id=tenant,
                    object_type="message",
                    object_id=id_,
                    model_id="synthetic",
                    model_revision="1",
                    dimension=1024,
                    embedding=[1.0] + [0.0] * 1023,
                    content_hash=id_,
                )
            )
        await session.commit()
    # Unscoped legacy rows are never imported into the active relationship.
    assert (await load(factory)).relationship.interaction_count == 0

    async def lookup(tenant: str, identity: str) -> tuple[str, str, str]:
        return ("wechat", "i1", "u1")

    await SqlSocialForgetter(factory, lookup).forget(
        tenant_id=SCOPE.tenant_id,
        subject_identity_id="id-u1",
        predicates=(),
    )
    assert (await load(factory)).relationship.interaction_count == 0
    async with factory() as session:
        assert await session.get(RelationshipStateRow, ("agent", "u1")) is None
        assert (await session.scalars(select(EmbeddingRow.object_id))).all() == [
            "social-legacy-sentinel"
        ]
