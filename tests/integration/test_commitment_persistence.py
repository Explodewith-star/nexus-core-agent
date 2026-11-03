"""Commitment memory persistence and conversation-scope integration checks."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.identity.api import build_resolve_identity
from nexus.modules.knowledge.api import build_commitment_memory
from nexus.modules.knowledge.infrastructure.repositories import SqlForgetStore
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
TENANT_ID = "t1"
INSTANCE = "wx-commitment"
AGENT_ID = "wxid_commitment_agent"


@pytest.fixture
async def store() -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], str, str]]:
    engine = create_engine(get_settings().database_url)
    session_factory = create_session_factory(engine)
    suffix = uuid4().hex
    user_id = f"wxid_commitment_{suffix}"
    conversation_id = f"commitment-{suffix}@chatroom"
    try:
        yield session_factory, user_id, conversation_id
    finally:
        async with session_factory() as session:
            await session.execute(
                text("DELETE FROM commitment_records WHERE conversation_id = :conversation_id"),
                {"conversation_id": conversation_id},
            )
            await session.execute(
                text(
                    "DELETE FROM channel_identities "
                    "WHERE channel_instance_id = :instance AND channel_user_id = :user_id"
                ),
                {"instance": INSTANCE, "user_id": user_id},
            )
            await session.commit()
        await engine.dispose()


async def test_commitments_round_trip_with_source_and_room_scope(store) -> None:  # type: ignore[no-untyped-def]
    session_factory, user_id, conversation_id = store
    identity = build_resolve_identity(session_factory)
    service = build_commitment_memory(
        session_factory,
        identity=identity,
        agent_channel_user_id=AGENT_ID,
    )
    requested = await service.intercept(
        tenant_id=TENANT_ID,
        workspace_id="w1",
        channel_type="wechat_desktop",
        channel_instance_id=INSTANCE,
        channel_user_id=user_id,
        conversation_id=conversation_id,
        source_message_id=f"{conversation_id}:1",
        text="记一下：小王欠我：一顿饭",
        at=NOW,
    )
    assert requested is not None
    assert requested.action == "commitment_confirmation_requested"

    confirmed = await service.intercept(
        tenant_id=TENANT_ID,
        workspace_id="w1",
        channel_type="wechat_desktop",
        channel_instance_id=INSTANCE,
        channel_user_id=user_id,
        conversation_id=conversation_id,
        source_message_id=f"{conversation_id}:2",
        text="确认",
        at=NOW + timedelta(seconds=1),
    )
    assert confirmed is not None
    assert confirmed.action == "commitment_recorded"

    context = await service.describe(
        tenant_id=TENANT_ID,
        conversation_id=conversation_id,
        channel_user_id=user_id,
    )
    assert "小王 欠 你：一顿饭" in context
    assert (
        await service.describe(
            tenant_id=TENANT_ID,
            conversation_id="another-room",
            channel_user_id=user_id,
        )
        == ""
    )

    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT source_message_id, status, source_quote "
                    "FROM commitment_records WHERE conversation_id = :conversation_id"
                ),
                {"conversation_id": conversation_id},
            )
        ).one()
    assert row.source_message_id == f"{conversation_id}:1"
    assert row.status == "open"
    assert row.source_quote == "小王欠我：一顿饭"

    completed = await service.intercept(
        tenant_id=TENANT_ID,
        workspace_id="w1",
        channel_type="wechat_desktop",
        channel_instance_id=INSTANCE,
        channel_user_id=user_id,
        conversation_id=conversation_id,
        source_message_id=f"{conversation_id}:3",
        text="结清：小王欠我：一顿饭",
        at=NOW + timedelta(seconds=2),
    )
    assert completed is not None
    assert completed.action == "commitment_completed"
    async with session_factory() as session:
        completion = (
            await session.execute(
                text(
                    "SELECT status, completion_message_id, completion_quote "
                    "FROM commitment_records WHERE conversation_id = :conversation_id"
                ),
                {"conversation_id": conversation_id},
            )
        ).one()
    assert completion.status == "completed"
    assert completion.completion_message_id == f"{conversation_id}:3"
    assert completion.completion_quote == "小王欠我：一顿饭"

    identity_id = await identity.resolve(
        tenant_id=TENANT_ID,
        channel_type="wechat_desktop",
        channel_instance_id=INSTANCE,
        channel_user_id=user_id,
        seen_at=NOW,
    )
    deleted = await SqlForgetStore(session_factory).delete_commitments(
        tenant_id=TENANT_ID,
        subject_identity_id=identity_id,
        predicates=(),
    )
    assert deleted == 1
    assert (
        await service.describe(
            tenant_id=TENANT_ID,
            conversation_id=conversation_id,
            channel_user_id=user_id,
        )
        == ""
    )
