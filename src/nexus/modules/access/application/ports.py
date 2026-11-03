"""Persistence contracts for access use cases."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from nexus.modules.access.domain.command import AdminAction, AdminCommand, AdminCommandStatus
from nexus.modules.access.domain.roles import Role
from nexus.modules.access.domain.scope import ChatGrant, ChatKind
from nexus.shared.application.uow import UnitOfWork


@dataclass(frozen=True, kw_only=True)
class RoleRecord:
    tenant_id: str
    channel_instance_id: str
    channel_user_id: str
    identity_id: str
    role: Role
    source: str
    granted_by: str | None
    granted_at: datetime


@dataclass(frozen=True, kw_only=True)
class GrantRecord:
    grant_id: str
    tenant_id: str
    channel_instance_id: str
    grant: ChatGrant
    display_name: str | None
    source: str
    created_by: str | None
    created_at: datetime


@dataclass(frozen=True, kw_only=True)
class PolicyGrant:
    grant: ChatGrant
    display_name: str | None = None


@dataclass(frozen=True, kw_only=True)
class PolicyState:
    tenant_id: str
    channel_instance_id: str
    bootstrap_complete: bool
    allowlist_enabled: bool
    admin_blocked_until: datetime | None
    version: int
    updated_at: datetime


@dataclass(frozen=True, kw_only=True)
class AccessPolicySnapshot:
    tenant_id: str
    channel_instance_id: str
    version: int
    updated_at: datetime
    allow: tuple[str, ...]
    deny: tuple[str, ...]
    empty_means_all: bool
    creator_chat_id: str | None


@dataclass(frozen=True, kw_only=True)
class AccessDecision:
    allowed: bool
    role: Role
    reason_code: str


class AccessControl(Protocol):
    @property
    def owner_channel_user_id(self) -> str: ...

    async def decide_message(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        conversation_id: str,
        sender_channel_user_id: str,
        is_direct_message: bool,
    ) -> AccessDecision: ...


@dataclass(frozen=True, kw_only=True)
class AccessHealth:
    enabled: bool
    owner_bound: bool
    allow_count: int
    deny_count: int
    pending_commands: int


@dataclass(frozen=True, kw_only=True)
class AdminCommandExecution:
    resolution: str
    action: AdminAction | None
    target_chat_id: str | None
    target_kind: ChatKind | None


class AccessRoleRepository(Protocol):
    async def get_active(
        self, *, tenant_id: str, channel_instance_id: str, channel_user_id: str
    ) -> RoleRecord | None: ...

    async def list_active(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        source: str | None = None,
    ) -> Sequence[RoleRecord]: ...

    async def add(self, record: RoleRecord) -> None: ...

    async def revoke(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        channel_user_id: str,
        at: datetime,
    ) -> bool: ...


class ChatGrantRepository(Protocol):
    async def get_active(
        self, *, tenant_id: str, channel_instance_id: str, chat_id: str
    ) -> GrantRecord | None: ...

    async def list_active(
        self, *, tenant_id: str, channel_instance_id: str
    ) -> Sequence[GrantRecord]: ...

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
    ) -> None: ...

    async def revoke(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        chat_id: str,
        by: str | None,
        at: datetime,
    ) -> bool: ...


class AdminCommandRepository(Protocol):
    async def add(self, command: AdminCommand) -> bool: ...

    async def find_by_source(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        source_message_id: str,
    ) -> AdminCommand | None: ...

    async def find_by_confirmation_message(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        conversation_id: str,
        confirmation_message_id: str,
    ) -> AdminCommand | None: ...

    async def get(self, *, command_id: str) -> AdminCommand | None: ...

    async def find_latest_undoable(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_identity_id: str,
        conversation_id: str,
        since: datetime,
    ) -> AdminCommand | None: ...

    async def find_pending(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        conversation_id: str,
    ) -> AdminCommand | None: ...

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
    ) -> AdminCommand | None: ...

    async def set_status(
        self,
        *,
        command_id: str,
        status: AdminCommandStatus,
        resolution: str | None,
        resolved_by_message_id: str | None = None,
        at: datetime,
    ) -> None: ...

    async def update_payload(self, *, command_id: str, payload: Mapping[str, object]) -> None: ...

    async def count_recent(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        since: datetime,
    ) -> int: ...

    async def count_pending(self, *, tenant_id: str, channel_instance_id: str) -> int: ...


class AccessPolicyStateRepository(Protocol):
    async def get_or_create(
        self, *, tenant_id: str, channel_instance_id: str, now: datetime
    ) -> PolicyState: ...

    async def mark_bootstrap_complete(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        allowlist_enabled: bool,
        now: datetime,
    ) -> PolicyState: ...

    async def set_allowlist_enabled(
        self, *, tenant_id: str, channel_instance_id: str, enabled: bool, now: datetime
    ) -> PolicyState: ...

    async def set_admin_blocked_until(
        self, *, tenant_id: str, channel_instance_id: str, blocked_until: datetime
    ) -> PolicyState: ...

    async def bump(
        self, *, tenant_id: str, channel_instance_id: str, now: datetime
    ) -> PolicyState: ...

    async def get(self, *, tenant_id: str, channel_instance_id: str) -> PolicyState | None: ...

    async def get_for_update(
        self, *, tenant_id: str, channel_instance_id: str
    ) -> PolicyState | None: ...


class AccessAuditRepository(Protocol):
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
    ) -> None: ...


class AccessUnitOfWork(UnitOfWork, Protocol):
    roles: AccessRoleRepository
    grants: ChatGrantRepository
    commands: AdminCommandRepository
    policy_state: AccessPolicyStateRepository
    audit: AccessAuditRepository
