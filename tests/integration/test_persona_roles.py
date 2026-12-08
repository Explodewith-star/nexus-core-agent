"""Live-schema checks for persona role scope, consent and queued sends."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete

from nexus.bootstrap.container import _make_response_source_validity
from nexus.modules.conversation.application.role_relationships import PersonaRole, RoleVariant
from nexus.modules.conversation.domain.social import SocialScope
from nexus.modules.conversation.infrastructure.models import (
    ConversationRow,
    InboundEventRow,
    MessageRow,
    PersonaRoleBindingRow,
)
from nexus.modules.conversation.infrastructure.role_relationships import SqlRoleRelationships
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration


async def test_revoked_grant_cannot_send_or_revive_after_consent_is_reopened() -> None:
    now = datetime(2026, 12, 8, tzinfo=UTC)
    tenant = uuid4().hex
    peer = f"wxid_{tenant}"
    scope = SocialScope(
        tenant_id=tenant,
        channel_type="wechat_desktop",
        channel_instance_id="role-test",
        agent_id="wxid_test_agent",
        user_id=peer,
        conversation_id=peer,
        direct=True,
    )
    engine = create_engine(get_settings().database_url)
    factory = create_session_factory(engine)
    roles = SqlRoleRelationships(factory)
    verifier = _make_response_source_validity(factory, persona_role_agent_id=scope.agent_id)
    ids = [f"{tenant}:{n}" for n in range(5)]
    try:
        async with factory.begin() as session:
            session.add(
                ConversationRow(
                    tenant_id=tenant,
                    channel_type=scope.channel_type,
                    channel_instance_id=scope.channel_instance_id,
                    conversation_id=peer,
                    kind="direct",
                )
            )
            await session.flush()
            for index, message_id in enumerate(ids):
                occurred = now + timedelta(seconds=index + 1)
                session.add(
                    MessageRow(
                        message_id=message_id,
                        conversation_id=peer,
                        sender_channel_user_id=peer,
                        occurred_at=occurred,
                        content={},
                    )
                )
                session.add(
                    InboundEventRow(
                        event_id=message_id,
                        idempotency_key=message_id,
                        tenant_id=tenant,
                        channel_instance_id=scope.channel_instance_id,
                        channel_type=scope.channel_type,
                        conversation_id=peer,
                        message_id=message_id,
                        event_type="message.created",
                        payload={},
                        occurred_at=occurred,
                    )
                )
        binding = await roles.bind(
            scope,
            PersonaRole.MOTHER,
            RoleVariant.UNSPECIFIED,
            actor="creator",
            at=now,
            expected_binding_id=None,
            allow_self=False,
        )
        assert await roles.for_message(scope, ids[1]) is None
        assert not await roles.set_private_consent(scope, ids[0], allow=True)
        assert await roles.set_private_consent(
            scope, ids[0], allow=True, expected_binding_id=binding
        )
        original = await roles.for_message(scope, ids[1])
        assert original is not None and original.role is PersonaRole.MOTHER
        assert await roles.for_message(replace(scope, direct=False), ids[1]) is None
        assert await roles.for_message(replace(scope, agent_id="different-agent"), ids[1]) is None
        assert await roles.for_message(replace(scope, channel_instance_id="other"), ids[1]) is None
        assert await roles.for_message(scope, "unobserved") is None
        assert await verifier(
            tenant, peer, scope.channel_instance_id, ids[1], [original.source_ref]
        )

        assert await roles.set_private_consent(scope, ids[2], allow=False)
        assert not await roles.set_private_consent(
            scope, ids[0], allow=True, expected_binding_id=binding
        )
        assert await roles.set_private_consent(
            scope, ids[3], allow=True, expected_binding_id=binding
        )
        renewed = await roles.for_message(scope, ids[4])
        assert renewed is not None and renewed != original
        assert not await verifier(
            tenant, peer, scope.channel_instance_id, ids[4], [original.source_ref]
        )
        assert await verifier(tenant, peer, scope.channel_instance_id, ids[4], [renewed.source_ref])
        assert await roles.unbind(scope, binding, at=now + timedelta(seconds=6))
        assert not await verifier(
            tenant, peer, scope.channel_instance_id, ids[4], [renewed.source_ref]
        )
    finally:
        async with factory.begin() as session:
            await session.execute(
                delete(PersonaRoleBindingRow).where(PersonaRoleBindingRow.tenant_id == tenant)
            )
            await session.execute(
                delete(InboundEventRow).where(InboundEventRow.tenant_id == tenant)
            )
            await session.execute(
                delete(ConversationRow).where(ConversationRow.tenant_id == tenant)
            )
        await engine.dispose()
