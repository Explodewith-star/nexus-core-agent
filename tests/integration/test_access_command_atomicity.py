"""PostgreSQL race test for single-use confirmation commands."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.access.application.ports import (
    AccessAuditRepository,
    AdminCommandRepository,
)
from nexus.modules.access.application.service import AccessService
from nexus.modules.access.domain.command import (
    AdminAction,
    AdminCommand,
    AdminCommandStatus,
    parameter_hash,
)
from nexus.modules.access.domain.roles import Role
from nexus.modules.access.domain.scope import ChatKind
from nexus.modules.access.infrastructure.models import (
    AccessPolicyStateRow,
    AccessRoleRow,
    AdminCommandRow,
    ChatGrantRow,
)
from nexus.modules.access.infrastructure.uow import SqlAccessUnitOfWork
from nexus.shared.application.clock import Clock
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)


class FixedClock(Clock):
    def now(self) -> datetime:
        return NOW


class NoopAudit(AccessAuditRepository):
    async def append(
        self,
        *,
        tenant_id: str,
        actor_type: str,
        actor_id: str | None,
        action: str,
        target_type: str | None,
        target_id: str | None,
        outcome: str,
        reason_code: str | None,
        detail: Mapping[str, object],
        occurred_at: datetime,
    ) -> None:
        return None


class BarrierCommands(AdminCommandRepository):
    def __init__(self, inner: AdminCommandRepository, barrier: asyncio.Barrier) -> None:
        self._inner = inner
        self._barrier = barrier

    async def add(self, command: AdminCommand) -> bool:
        return await self._inner.add(command)

    async def find_by_source(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        source_message_id: str,
    ) -> AdminCommand | None:
        return await self._inner.find_by_source(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            source_message_id=source_message_id,
        )

    async def find_by_confirmation_message(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        conversation_id: str,
        confirmation_message_id: str,
    ) -> AdminCommand | None:
        return await self._inner.find_by_confirmation_message(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            actor_channel_user_id=actor_channel_user_id,
            conversation_id=conversation_id,
            confirmation_message_id=confirmation_message_id,
        )

    async def get(self, *, command_id: str) -> AdminCommand | None:
        return await self._inner.get(command_id=command_id)

    async def find_latest_undoable(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_identity_id: str,
        conversation_id: str,
        since: datetime,
    ) -> AdminCommand | None:
        return await self._inner.find_latest_undoable(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            actor_identity_id=actor_identity_id,
            conversation_id=conversation_id,
            since=since,
        )

    async def find_pending(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        conversation_id: str,
    ) -> AdminCommand | None:
        return await self._inner.find_pending(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            actor_channel_user_id=actor_channel_user_id,
            conversation_id=conversation_id,
        )

    async def consume(
        self,
        *,
        command_id: str,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        conversation_id: str,
        confirmation_message_id: str,
        now: datetime,
    ) -> AdminCommand | None:
        await self._barrier.wait()
        return await self._inner.consume(
            command_id=command_id,
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            actor_channel_user_id=actor_channel_user_id,
            conversation_id=conversation_id,
            confirmation_message_id=confirmation_message_id,
            now=now,
        )

    async def set_status(
        self,
        *,
        command_id: str,
        status: AdminCommandStatus,
        resolution: str | None,
        resolved_by_message_id: str | None = None,
        at: datetime,
    ) -> None:
        await self._inner.set_status(
            command_id=command_id,
            status=status,
            resolution=resolution,
            resolved_by_message_id=resolved_by_message_id,
            at=at,
        )

    async def update_payload(self, *, command_id: str, payload: Mapping[str, object]) -> None:
        await self._inner.update_payload(command_id=command_id, payload=payload)

    async def count_recent(
        self, *, tenant_id: str, channel_instance_id: str, since: datetime
    ) -> int:
        return await self._inner.count_recent(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            since=since,
        )

    async def count_pending(self, *, tenant_id: str, channel_instance_id: str) -> int:
        return await self._inner.count_pending(
            tenant_id=tenant_id, channel_instance_id=channel_instance_id
        )


class AuditlessSqlAccessUnitOfWork(SqlAccessUnitOfWork):
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], barrier: asyncio.Barrier
    ) -> None:
        super().__init__(session_factory)
        self._barrier = barrier

    async def __aenter__(self) -> AuditlessSqlAccessUnitOfWork:
        await super().__aenter__()
        self.commands = BarrierCommands(self.commands, self._barrier)
        self.audit = NoopAudit()
        return self


async def test_two_confirmations_consume_one_command_once() -> None:
    settings = get_settings()
    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    tenant_id = f"atomic-{uuid4().hex}"
    channel_instance_id = f"atomic-{uuid4().hex}"
    owner = f"wxid_owner_{uuid4().hex}"
    actor_identity_id = f"idn_{uuid4().hex}"
    target = f"wxid_target_{uuid4().hex}"
    barrier = asyncio.Barrier(2)
    access = AccessService(
        lambda: AuditlessSqlAccessUnitOfWork(session_factory, barrier),
        clock=FixedClock(),
        owner_channel_user_id=owner,
        agent_channel_user_id="wxid_agent",
        legacy_whitelist=(),
    )
    command = AdminCommand(
        command_id=f"adm_{uuid4().hex}",
        tenant_id=tenant_id,
        channel_instance_id=channel_instance_id,
        actor_type="channel_user",
        actor_identity_id=actor_identity_id,
        actor_channel_user_id=owner,
        conversation_id=owner,
        source_message_id=f"proposal_{uuid4().hex}",
        action=AdminAction.ALLOW_ADD,
        target_chat_id=target,
        target_kind=ChatKind.DIRECT,
        payload={
            "parameter_hash": parameter_hash(
                action=AdminAction.ALLOW_ADD,
                target_chat_id=target,
                target_kind=ChatKind.DIRECT,
            ),
            "display_name": target,
        },
        status=AdminCommandStatus.AWAITING,
        requested_at=NOW,
        expires_at=NOW + timedelta(minutes=10),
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
                    updated_at=NOW,
                )
            )
            session.add(
                AccessRoleRow(
                    role_id=f"rol_{uuid4().hex}",
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    channel_user_id=owner,
                    identity_id=actor_identity_id,
                    role=Role.CREATOR.value,
                    source="bootstrap",
                    granted_by=None,
                    granted_at=NOW,
                )
            )
            await session.commit()

        async with AuditlessSqlAccessUnitOfWork(session_factory, barrier) as uow:
            assert await uow.commands.add(command)
            await uow.commit()

        results = await asyncio.gather(
            access.execute_pending_command(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                actor_channel_user_id=owner,
                conversation_id=owner,
                command_id=command.command_id,
                confirmation_message_id="confirm_a",
                at=NOW + timedelta(seconds=1),
            ),
            access.execute_pending_command(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                actor_channel_user_id=owner,
                conversation_id=owner,
                command_id=command.command_id,
                confirmation_message_id="confirm_b",
                at=NOW + timedelta(seconds=1),
            ),
        )

        assert sorted(item.resolution for item in results) == ["added", "already_processed"]
        async with session_factory() as session:
            grant_count = await session.scalar(
                select(ChatGrantRow.grant_id).where(
                    ChatGrantRow.tenant_id == tenant_id,
                    ChatGrantRow.channel_instance_id == channel_instance_id,
                    ChatGrantRow.chat_id == target,
                    ChatGrantRow.revoked_at.is_(None),
                )
            )
            stored = await session.get(AdminCommandRow, command.command_id)
        assert grant_count is not None
        assert stored is not None
        assert stored.status == AdminCommandStatus.EXECUTED.value
    finally:
        async with session_factory() as session:
            await session.execute(
                delete(AdminCommandRow).where(
                    AdminCommandRow.tenant_id == tenant_id,
                    AdminCommandRow.channel_instance_id == channel_instance_id,
                )
            )
            await session.execute(
                delete(ChatGrantRow).where(
                    ChatGrantRow.tenant_id == tenant_id,
                    ChatGrantRow.channel_instance_id == channel_instance_id,
                )
            )
            await session.execute(
                delete(AccessRoleRow).where(
                    AccessRoleRow.tenant_id == tenant_id,
                    AccessRoleRow.channel_instance_id == channel_instance_id,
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
