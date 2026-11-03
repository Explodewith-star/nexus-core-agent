"""PostgreSQL integration test for the pre-generation access gate."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from nexus.modules.access.application.service import AccessService
from nexus.modules.access.infrastructure.models import AccessPolicyStateRow, ChatGrantRow
from nexus.modules.access.infrastructure.uow import SqlAccessUnitOfWork
from nexus.modules.conversation.application.produce_response import (
    ProduceResponseCommand,
    ProduceResponseHandler,
)
from nexus.modules.conversation.application.prompt import StableBlocks
from nexus.modules.conversation.application.reply import ReplyGenerationConfig, ReplyGenerator
from nexus.modules.conversation.application.reply_pipeline import ReplyPipeline
from nexus.modules.conversation.domain.output_policy import OutputPolicy
from nexus.modules.conversation.domain.participation import (
    ParticipationConfig,
    ParticipationPolicy,
    ParticipationSignal,
)
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.modules.conversation.infrastructure.models import ChatActionRow
from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork
from nexus.shared.application.llm import LlmRequest, LlmResponse
from nexus.shared.application.result import Ok
from nexus.shared.infra.clock import SystemClock
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory
from nexus.shared.infra.outbox import OutboxRow

pytestmark = pytest.mark.integration


class NeverCallLlm:
    async def complete(self, request: LlmRequest) -> LlmResponse:
        raise AssertionError("access-denied messages must not reach the model")


async def test_denied_chat_is_audited_without_model_or_outbox() -> None:
    settings = get_settings()
    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    tenant_id = f"access-test-{uuid4().hex}"
    channel_instance_id = f"access-{uuid4().hex}"
    conversation_id = f"{uuid4().hex}@chatroom"
    message_id = f"access-denied-{uuid4().hex}"
    now = datetime.now(UTC)
    access = AccessService(
        lambda: SqlAccessUnitOfWork(session_factory),
        clock=SystemClock(),
        owner_channel_user_id="wxid_creator",
        agent_channel_user_id="wxid_agent",
        legacy_whitelist=(),
    )
    handler = ProduceResponseHandler(
        uow_factory=lambda: SqlAlchemyUnitOfWork(session_factory),
        clock=SystemClock(),
        pipeline=ReplyPipeline(
            participation=ParticipationPolicy(ParticipationConfig()),
            generator=ReplyGenerator(NeverCallLlm(), SystemClock(), ReplyGenerationConfig()),
            output_policy=OutputPolicy(),
        ),
        access=access,
    )
    try:
        async with session_factory() as session:
            session.add(
                AccessPolicyStateRow(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    bootstrap_complete=True,
                    allowlist_enabled=False,
                    version=1,
                    updated_at=now,
                )
            )
            session.add(
                ChatGrantRow(
                    grant_id=f"grt_{uuid4().hex}",
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    chat_id=conversation_id,
                    kind="group",
                    effect="deny",
                    source="cli",
                )
            )
            await session.commit()

        result = await handler.handle(
            ProduceResponseCommand(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                channel_type="wechat_desktop",
                channel_instance_id=channel_instance_id,
                message=IncomingMessage(
                    message_id=message_id,
                    sender_channel_user_id="wxid_member",
                    occurred_at=now,
                ),
                signal=ParticipationSignal(
                    message_id=message_id,
                    occurred_at=now,
                    text="这条不能回复",
                    sender_id="wxid_member",
                    is_direct_message=False,
                ),
                stable=StableBlocks(rules="群聊规则", persona="人设"),
            )
        )

        assert isinstance(result, Ok)
        assert result.value.sendable is False
        async with session_factory() as session:
            action = (
                await session.execute(
                    select(ChatActionRow).where(ChatActionRow.target_message_id == message_id)
                )
            ).scalar_one()
            outbox_count = await session.scalar(
                select(func.count())
                .select_from(OutboxRow)
                .where(OutboxRow.aggregate_id == conversation_id)
            )
        assert action.reason_code == "access_denied"
        assert outbox_count == 0
    finally:
        async with session_factory() as session:
            await session.execute(
                delete(ChatActionRow).where(ChatActionRow.target_message_id == message_id)
            )
            await session.execute(
                delete(ChatGrantRow).where(
                    ChatGrantRow.tenant_id == tenant_id,
                    ChatGrantRow.channel_instance_id == channel_instance_id,
                )
            )
            await session.execute(
                delete(AccessPolicyStateRow).where(
                    AccessPolicyStateRow.tenant_id == tenant_id,
                    AccessPolicyStateRow.channel_instance_id == channel_instance_id,
                )
            )
            await session.commit()
        await engine.dispose()
