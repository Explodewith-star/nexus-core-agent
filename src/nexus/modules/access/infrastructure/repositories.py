"""PostgreSQL repositories for access control."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from nexus.modules.access.application.ports import (
    GrantRecord,
    PolicyState,
    RoleRecord,
)
from nexus.modules.access.domain.command import AdminAction, AdminCommand, AdminCommandStatus
from nexus.modules.access.domain.roles import Role
from nexus.modules.access.domain.scope import ChatGrant, ChatKind, GrantEffect
from nexus.modules.access.infrastructure.models import (
    AccessPolicyStateRow,
    AccessRoleRow,
    AdminCommandRow,
    ChatGrantRow,
)
from nexus.shared.infra.audit import AuditLogRow


class SqlAccessRoleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_active(
        self, *, tenant_id: str, channel_instance_id: str, channel_user_id: str
    ) -> RoleRecord | None:
        stmt = select(AccessRoleRow).where(
            AccessRoleRow.tenant_id == tenant_id,
            AccessRoleRow.channel_instance_id == channel_instance_id,
            AccessRoleRow.channel_user_id == channel_user_id,
            AccessRoleRow.revoked_at.is_(None),
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return None if row is None else _role_record(row)

    async def list_active(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        source: str | None = None,
    ) -> Sequence[RoleRecord]:
        conditions = [
            AccessRoleRow.tenant_id == tenant_id,
            AccessRoleRow.channel_instance_id == channel_instance_id,
            AccessRoleRow.revoked_at.is_(None),
        ]
        if source is not None:
            conditions.append(AccessRoleRow.source == source)
        rows = (
            await self._session.execute(
                select(AccessRoleRow).where(*conditions).order_by(AccessRoleRow.granted_at)
            )
        ).scalars()
        return tuple(_role_record(row) for row in rows)

    async def add(self, record: RoleRecord) -> None:
        self._session.add(
            AccessRoleRow(
                role_id=f"rol_{uuid.uuid4().hex}",
                tenant_id=record.tenant_id,
                channel_instance_id=record.channel_instance_id,
                channel_user_id=record.channel_user_id,
                identity_id=record.identity_id,
                role=record.role.value,
                source=record.source,
                granted_by=record.granted_by,
                granted_at=record.granted_at,
            )
        )
        await self._session.flush()

    async def revoke(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        channel_user_id: str,
        at: datetime,
    ) -> bool:
        result = await self._session.execute(
            update(AccessRoleRow)
            .where(
                AccessRoleRow.tenant_id == tenant_id,
                AccessRoleRow.channel_instance_id == channel_instance_id,
                AccessRoleRow.channel_user_id == channel_user_id,
                AccessRoleRow.revoked_at.is_(None),
            )
            .values(revoked_at=at)
            .returning(AccessRoleRow.role_id)
        )
        return result.scalar_one_or_none() is not None


class SqlChatGrantRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_active(
        self, *, tenant_id: str, channel_instance_id: str, chat_id: str
    ) -> GrantRecord | None:
        stmt = select(ChatGrantRow).where(
            ChatGrantRow.tenant_id == tenant_id,
            ChatGrantRow.channel_instance_id == channel_instance_id,
            ChatGrantRow.chat_id == chat_id,
            ChatGrantRow.revoked_at.is_(None),
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return None if row is None else _grant_record(row)

    async def list_active(
        self, *, tenant_id: str, channel_instance_id: str
    ) -> Sequence[GrantRecord]:
        stmt = (
            select(ChatGrantRow)
            .where(
                ChatGrantRow.tenant_id == tenant_id,
                ChatGrantRow.channel_instance_id == channel_instance_id,
                ChatGrantRow.revoked_at.is_(None),
            )
            .order_by(ChatGrantRow.chat_id)
        )
        rows = (await self._session.execute(stmt)).scalars()
        return tuple(_grant_record(row) for row in rows)

    async def add(
        self,
        *,
        grant_id: str,
        tenant_id: str,
        channel_instance_id: str,
        grant: ChatGrant,
        display_name: str | None,
        source: str,
        created_by: str | None,
        created_at: datetime,
    ) -> None:
        self._session.add(
            ChatGrantRow(
                grant_id=grant_id,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                chat_id=grant.chat_id,
                kind=grant.kind.value,
                effect=grant.effect.value,
                display_name=display_name,
                source=source,
                created_by=created_by,
                created_at=created_at,
            )
        )
        await self._session.flush()

    async def revoke(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        chat_id: str,
        by: str | None,
        at: datetime,
    ) -> bool:
        result = await self._session.execute(
            update(ChatGrantRow)
            .where(
                ChatGrantRow.tenant_id == tenant_id,
                ChatGrantRow.channel_instance_id == channel_instance_id,
                ChatGrantRow.chat_id == chat_id,
                ChatGrantRow.revoked_at.is_(None),
            )
            .values(revoked_at=at, revoked_by=by)
            .returning(ChatGrantRow.grant_id)
        )
        return result.scalar_one_or_none() is not None


class SqlAdminCommandRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, command: AdminCommand) -> bool:
        stmt = (
            pg_insert(AdminCommandRow)
            .values(
                command_id=command.command_id,
                tenant_id=command.tenant_id,
                channel_instance_id=command.channel_instance_id,
                actor_type=command.actor_type,
                actor_identity_id=command.actor_identity_id,
                actor_channel_user_id=command.actor_channel_user_id,
                conversation_id=command.conversation_id,
                source_message_id=command.source_message_id,
                action=command.action.value,
                target_chat_id=command.target_chat_id,
                target_kind=command.target_kind.value if command.target_kind else None,
                payload=command.payload,
                status=command.status.value,
                requested_at=command.requested_at,
                expires_at=command.expires_at,
                resolved_at=command.resolved_at,
                resolved_by_message_id=command.resolved_by_message_id,
                resolution=command.resolution,
            )
            .on_conflict_do_nothing(constraint="uq_admin_commands_source")
            .returning(AdminCommandRow.command_id)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def find_by_source(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        source_message_id: str,
    ) -> AdminCommand | None:
        stmt = select(AdminCommandRow).where(
            AdminCommandRow.tenant_id == tenant_id,
            AdminCommandRow.channel_instance_id == channel_instance_id,
            AdminCommandRow.source_message_id == source_message_id,
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return None if row is None else _admin_command(row)

    async def find_by_confirmation_message(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        conversation_id: str,
        confirmation_message_id: str,
    ) -> AdminCommand | None:
        stmt = select(AdminCommandRow).where(
            AdminCommandRow.tenant_id == tenant_id,
            AdminCommandRow.channel_instance_id == channel_instance_id,
            AdminCommandRow.actor_channel_user_id == actor_channel_user_id,
            AdminCommandRow.conversation_id == conversation_id,
            AdminCommandRow.resolved_by_message_id == confirmation_message_id,
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return None if row is None else _admin_command(row)

    async def get(self, *, command_id: str) -> AdminCommand | None:
        row = (
            await self._session.execute(
                select(AdminCommandRow).where(AdminCommandRow.command_id == command_id)
            )
        ).scalar_one_or_none()
        return None if row is None else _admin_command(row)

    async def find_latest_undoable(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_identity_id: str,
        conversation_id: str,
        since: datetime,
    ) -> AdminCommand | None:
        rows = (
            await self._session.execute(
                select(AdminCommandRow)
                .where(
                    AdminCommandRow.tenant_id == tenant_id,
                    AdminCommandRow.channel_instance_id == channel_instance_id,
                    AdminCommandRow.actor_identity_id == actor_identity_id,
                    AdminCommandRow.conversation_id == conversation_id,
                    AdminCommandRow.status == AdminCommandStatus.EXECUTED.value,
                    AdminCommandRow.action.in_(
                        [
                            AdminAction.ALLOW_ADD.value,
                            AdminAction.ALLOW_REMOVE.value,
                            AdminAction.DENY_ADD.value,
                            AdminAction.DENY_REMOVE.value,
                        ]
                    ),
                    AdminCommandRow.requested_at >= since,
                )
                .order_by(AdminCommandRow.resolved_at.desc())
                .limit(50)
            )
        ).scalars()
        for row in rows:
            if row.payload.get("undoable") is True and not row.payload.get("undone_by"):
                return _admin_command(row)
        return None

    async def find_pending(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        conversation_id: str,
    ) -> AdminCommand | None:
        stmt = (
            select(AdminCommandRow)
            .where(
                AdminCommandRow.tenant_id == tenant_id,
                AdminCommandRow.channel_instance_id == channel_instance_id,
                AdminCommandRow.actor_channel_user_id == actor_channel_user_id,
                AdminCommandRow.conversation_id == conversation_id,
                AdminCommandRow.status == AdminCommandStatus.AWAITING.value,
            )
            .order_by(AdminCommandRow.requested_at.desc())
            .limit(1)
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return None if row is None else _admin_command(row)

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
        stmt = (
            update(AdminCommandRow)
            .where(
                AdminCommandRow.command_id == command_id,
                AdminCommandRow.tenant_id == tenant_id,
                AdminCommandRow.channel_instance_id == channel_instance_id,
                AdminCommandRow.actor_channel_user_id == actor_channel_user_id,
                AdminCommandRow.conversation_id == conversation_id,
                AdminCommandRow.status == AdminCommandStatus.AWAITING.value,
                AdminCommandRow.expires_at > now,
            )
            .values(
                status=AdminCommandStatus.EXECUTED.value,
                resolved_at=now,
                resolved_by_message_id=confirmation_message_id,
            )
            .returning(AdminCommandRow)
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return None if row is None else _admin_command(row)

    async def set_status(
        self,
        *,
        command_id: str,
        status: AdminCommandStatus,
        resolution: str | None,
        resolved_by_message_id: str | None = None,
        at: datetime,
    ) -> None:
        expected_statuses = (
            [AdminCommandStatus.EXECUTED.value, AdminCommandStatus.AWAITING.value]
            if status in {AdminCommandStatus.EXECUTED, AdminCommandStatus.FAILED}
            else [AdminCommandStatus.AWAITING.value]
        )
        await self._session.execute(
            update(AdminCommandRow)
            .where(
                AdminCommandRow.command_id == command_id,
                AdminCommandRow.status.in_(expected_statuses),
            )
            .values(
                status=status.value,
                resolution=resolution,
                resolved_at=at,
                resolved_by_message_id=resolved_by_message_id,
            )
        )

    async def update_payload(self, *, command_id: str, payload: Mapping[str, object]) -> None:
        await self._session.execute(
            update(AdminCommandRow)
            .where(AdminCommandRow.command_id == command_id)
            .values(payload=dict(payload))
        )

    async def count_recent(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        since: datetime,
    ) -> int:
        stmt = (
            select(func.count())
            .select_from(AdminCommandRow)
            .where(
                AdminCommandRow.tenant_id == tenant_id,
                AdminCommandRow.channel_instance_id == channel_instance_id,
                AdminCommandRow.requested_at >= since,
                AdminCommandRow.status != AdminCommandStatus.FAILED.value,
            )
        )
        return int((await self._session.execute(stmt)).scalar_one())

    async def count_pending(self, *, tenant_id: str, channel_instance_id: str) -> int:
        stmt = (
            select(func.count())
            .select_from(AdminCommandRow)
            .where(
                AdminCommandRow.tenant_id == tenant_id,
                AdminCommandRow.channel_instance_id == channel_instance_id,
                AdminCommandRow.status == AdminCommandStatus.AWAITING.value,
            )
        )
        return int((await self._session.execute(stmt)).scalar_one())


class SqlAccessPolicyStateRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_or_create(
        self, *, tenant_id: str, channel_instance_id: str, now: datetime
    ) -> PolicyState:
        stmt = (
            pg_insert(AccessPolicyStateRow)
            .values(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                bootstrap_complete=False,
                allowlist_enabled=False,
                version=0,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["tenant_id", "channel_instance_id"])
        )
        await self._session.execute(stmt)
        row = await self._get(
            tenant_id=tenant_id, channel_instance_id=channel_instance_id, lock=True
        )
        if row is None:
            raise RuntimeError("access_policy_state 行在插入后不存在")
        return _policy_state(row)

    async def mark_bootstrap_complete(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        allowlist_enabled: bool,
        now: datetime,
    ) -> PolicyState:
        stmt = (
            update(AccessPolicyStateRow)
            .where(
                AccessPolicyStateRow.tenant_id == tenant_id,
                AccessPolicyStateRow.channel_instance_id == channel_instance_id,
            )
            .values(
                bootstrap_complete=True,
                allowlist_enabled=allowlist_enabled,
                version=AccessPolicyStateRow.version + 1,
                updated_at=now,
            )
            .returning(AccessPolicyStateRow)
        )
        row = (await self._session.execute(stmt)).scalar_one()
        return _policy_state(row)

    async def set_allowlist_enabled(
        self, *, tenant_id: str, channel_instance_id: str, enabled: bool, now: datetime
    ) -> PolicyState:
        stmt = (
            update(AccessPolicyStateRow)
            .where(
                AccessPolicyStateRow.tenant_id == tenant_id,
                AccessPolicyStateRow.channel_instance_id == channel_instance_id,
            )
            .values(
                allowlist_enabled=enabled,
                version=AccessPolicyStateRow.version + 1,
                updated_at=now,
            )
            .returning(AccessPolicyStateRow)
        )
        row = (await self._session.execute(stmt)).scalar_one()
        return _policy_state(row)

    async def set_admin_blocked_until(
        self, *, tenant_id: str, channel_instance_id: str, blocked_until: datetime
    ) -> PolicyState:
        stmt = (
            update(AccessPolicyStateRow)
            .where(
                AccessPolicyStateRow.tenant_id == tenant_id,
                AccessPolicyStateRow.channel_instance_id == channel_instance_id,
            )
            .values(admin_blocked_until=blocked_until)
            .returning(AccessPolicyStateRow)
        )
        row = (await self._session.execute(stmt)).scalar_one()
        return _policy_state(row)

    async def bump(self, *, tenant_id: str, channel_instance_id: str, now: datetime) -> PolicyState:
        stmt = (
            update(AccessPolicyStateRow)
            .where(
                AccessPolicyStateRow.tenant_id == tenant_id,
                AccessPolicyStateRow.channel_instance_id == channel_instance_id,
            )
            .values(version=AccessPolicyStateRow.version + 1, updated_at=now)
            .returning(AccessPolicyStateRow)
        )
        row = (await self._session.execute(stmt)).scalar_one()
        return _policy_state(row)

    async def get(self, *, tenant_id: str, channel_instance_id: str) -> PolicyState | None:
        row = await self._get(tenant_id=tenant_id, channel_instance_id=channel_instance_id)
        return None if row is None else _policy_state(row)

    async def get_for_update(
        self, *, tenant_id: str, channel_instance_id: str
    ) -> PolicyState | None:
        row = await self._get(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            lock=True,
        )
        return None if row is None else _policy_state(row)

    async def _get(
        self, *, tenant_id: str, channel_instance_id: str, lock: bool = False
    ) -> AccessPolicyStateRow | None:
        stmt = select(AccessPolicyStateRow).where(
            AccessPolicyStateRow.tenant_id == tenant_id,
            AccessPolicyStateRow.channel_instance_id == channel_instance_id,
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self._session.execute(stmt)).scalar_one_or_none()


class SqlAccessAuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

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
        self._session.add(
            AuditLogRow(
                tenant_id=tenant_id,
                actor_type=actor_type,
                actor_id=actor_id,
                action=action,
                target_type=target_type,
                target_id=target_id,
                outcome=outcome,
                reason_code=reason_code,
                detail=dict(detail),
                occurred_at=occurred_at,
            )
        )


def _role_record(row: AccessRoleRow) -> RoleRecord:
    return RoleRecord(
        tenant_id=row.tenant_id,
        channel_instance_id=row.channel_instance_id,
        channel_user_id=row.channel_user_id,
        identity_id=row.identity_id,
        role=Role(row.role),
        source=row.source,
        granted_by=row.granted_by,
        granted_at=row.granted_at,
    )


def _grant_record(row: ChatGrantRow) -> GrantRecord:
    return GrantRecord(
        grant_id=row.grant_id,
        tenant_id=row.tenant_id,
        channel_instance_id=row.channel_instance_id,
        grant=ChatGrant(
            chat_id=row.chat_id,
            kind=ChatKind(row.kind),
            effect=GrantEffect(row.effect),
        ),
        display_name=row.display_name,
        source=row.source,
        created_by=row.created_by,
        created_at=row.created_at,
    )


def _admin_command(row: AdminCommandRow) -> AdminCommand:
    return AdminCommand(
        command_id=row.command_id,
        tenant_id=row.tenant_id,
        channel_instance_id=row.channel_instance_id,
        actor_type=row.actor_type,
        actor_identity_id=row.actor_identity_id,
        actor_channel_user_id=row.actor_channel_user_id,
        conversation_id=row.conversation_id,
        source_message_id=row.source_message_id,
        action=AdminAction(row.action),
        target_chat_id=row.target_chat_id,
        target_kind=ChatKind(row.target_kind) if row.target_kind else None,
        payload=dict(row.payload),
        status=AdminCommandStatus(row.status),
        requested_at=row.requested_at,
        expires_at=row.expires_at,
        resolved_at=row.resolved_at,
        resolution=row.resolution,
        resolved_by_message_id=row.resolved_by_message_id,
    )


def _policy_state(row: AccessPolicyStateRow) -> PolicyState:
    return PolicyState(
        tenant_id=row.tenant_id,
        channel_instance_id=row.channel_instance_id,
        bootstrap_complete=row.bootstrap_complete,
        allowlist_enabled=row.allowlist_enabled,
        admin_blocked_until=row.admin_blocked_until,
        version=row.version,
        updated_at=row.updated_at,
    )


__all__ = [
    "SqlAccessAuditRepository",
    "SqlAccessPolicyStateRepository",
    "SqlAccessRoleRepository",
    "SqlAdminCommandRepository",
    "SqlChatGrantRepository",
]
