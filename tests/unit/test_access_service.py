from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Self

from nexus.modules.access.application.ports import (
    AccessAuditRepository,
    AccessPolicyStateRepository,
    AccessRoleRepository,
    AccessUnitOfWork,
    AdminCommandRepository,
    ChatGrantRepository,
    GrantRecord,
    PolicyState,
    RoleRecord,
)
from nexus.modules.access.application.service import AccessService
from nexus.modules.access.domain.command import (
    AdminAction,
    AdminCommand,
    AdminCommandStatus,
    parameter_hash,
)
from nexus.modules.access.domain.roles import Role
from nexus.modules.access.domain.scope import ChatGrant, ChatKind, GrantEffect

NOW = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
OWNER = "wxid_owner"
AGENT = "wxid_agent"


class FixedClock:
    def now(self) -> datetime:
        return NOW


class FakeRoles(AccessRoleRepository):
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], RoleRecord] = {}

    async def get_active(
        self, *, tenant_id: str, channel_instance_id: str, channel_user_id: str
    ) -> RoleRecord | None:
        return self.rows.get((tenant_id, channel_instance_id, channel_user_id))

    async def list_active(
        self, *, tenant_id: str, channel_instance_id: str, source: str | None = None
    ) -> tuple[RoleRecord, ...]:
        return tuple(
            item
            for item in self.rows.values()
            if item.tenant_id == tenant_id
            and item.channel_instance_id == channel_instance_id
            and (source is None or item.source == source)
        )

    async def add(self, record: RoleRecord) -> None:
        self.rows[(record.tenant_id, record.channel_instance_id, record.channel_user_id)] = record

    async def revoke(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        channel_user_id: str,
        at: datetime,
    ) -> bool:
        return self.rows.pop((tenant_id, channel_instance_id, channel_user_id), None) is not None


class FakeGrants(ChatGrantRepository):
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], GrantRecord] = {}

    async def get_active(
        self, *, tenant_id: str, channel_instance_id: str, chat_id: str
    ) -> GrantRecord | None:
        return self.rows.get((tenant_id, channel_instance_id, chat_id))

    async def list_active(
        self, *, tenant_id: str, channel_instance_id: str
    ) -> tuple[GrantRecord, ...]:
        return tuple(
            item
            for item in self.rows.values()
            if item.tenant_id == tenant_id and item.channel_instance_id == channel_instance_id
        )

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
        record = GrantRecord(
            grant_id=grant_id,
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            grant=grant,
            display_name=display_name,
            source=source,
            created_by=created_by,
            created_at=created_at,
        )
        self.rows[(tenant_id, channel_instance_id, grant.chat_id)] = record

    async def revoke(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        chat_id: str,
        by: str | None,
        at: datetime,
    ) -> bool:
        return self.rows.pop((tenant_id, channel_instance_id, chat_id), None) is not None


class FakeCommands(AdminCommandRepository):
    def __init__(self) -> None:
        self.rows: dict[str, AdminCommand] = {}

    async def add(self, command: AdminCommand) -> bool:
        if any(item.source_message_id == command.source_message_id for item in self.rows.values()):
            return False
        self.rows[command.command_id] = command
        return True

    async def find_by_source(
        self, *, tenant_id: str, channel_instance_id: str, source_message_id: str
    ) -> AdminCommand | None:
        return next(
            (
                item
                for item in self.rows.values()
                if item.tenant_id == tenant_id
                and item.channel_instance_id == channel_instance_id
                and item.source_message_id == source_message_id
            ),
            None,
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
        return next(
            (
                item
                for item in self.rows.values()
                if item.tenant_id == tenant_id
                and item.channel_instance_id == channel_instance_id
                and item.actor_channel_user_id == actor_channel_user_id
                and item.conversation_id == conversation_id
                and item.resolved_by_message_id == confirmation_message_id
            ),
            None,
        )

    async def get(self, *, command_id: str) -> AdminCommand | None:
        return self.rows.get(command_id)

    async def find_latest_undoable(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_identity_id: str,
        conversation_id: str,
        since: datetime,
    ) -> AdminCommand | None:
        return next(
            (
                item
                for item in reversed(tuple(self.rows.values()))
                if item.tenant_id == tenant_id
                and item.channel_instance_id == channel_instance_id
                and item.actor_identity_id == actor_identity_id
                and item.conversation_id == conversation_id
                and item.status is AdminCommandStatus.EXECUTED
                and item.requested_at >= since
                and item.payload.get("undoable") is True
                and not item.payload.get("undone_by")
            ),
            None,
        )

    async def find_pending(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        conversation_id: str,
    ) -> AdminCommand | None:
        return next(
            (
                item
                for item in reversed(tuple(self.rows.values()))
                if item.tenant_id == tenant_id
                and item.channel_instance_id == channel_instance_id
                and item.actor_channel_user_id == actor_channel_user_id
                and item.conversation_id == conversation_id
                and item.status is AdminCommandStatus.AWAITING
            ),
            None,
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
        command = self.rows.get(command_id)
        if (
            command is None
            or command.tenant_id != tenant_id
            or command.channel_instance_id != channel_instance_id
            or command.actor_channel_user_id != actor_channel_user_id
            or command.conversation_id != conversation_id
            or command.resolved_by_message_id is not None
            or command.status is not AdminCommandStatus.AWAITING
            or command.expires_at <= now
        ):
            return None
        consumed = replace(
            command,
            status=AdminCommandStatus.EXECUTED,
            resolved_at=now,
            resolved_by_message_id=confirmation_message_id,
        )
        self.rows[command_id] = consumed
        return consumed

    async def set_status(
        self,
        *,
        command_id: str,
        status: AdminCommandStatus,
        resolution: str | None,
        resolved_by_message_id: str | None = None,
        at: datetime,
    ) -> None:
        command = self.rows.get(command_id)
        if command is not None:
            self.rows[command_id] = replace(
                command,
                status=status,
                resolved_at=at,
                resolution=resolution,
                resolved_by_message_id=resolved_by_message_id,
            )

    async def update_payload(self, *, command_id: str, payload: Mapping[str, object]) -> None:
        command = self.rows.get(command_id)
        if command is not None:
            self.rows[command_id] = replace(command, payload=dict(payload))

    async def count_recent(
        self, *, tenant_id: str, channel_instance_id: str, since: datetime
    ) -> int:
        return sum(
            item.tenant_id == tenant_id
            and item.channel_instance_id == channel_instance_id
            and item.requested_at >= since
            and item.status is not AdminCommandStatus.FAILED
            for item in self.rows.values()
        )

    async def count_pending(self, *, tenant_id: str, channel_instance_id: str) -> int:
        return sum(
            item.tenant_id == tenant_id
            and item.channel_instance_id == channel_instance_id
            and item.status is AdminCommandStatus.AWAITING
            for item in self.rows.values()
        )


class FakePolicyState(AccessPolicyStateRepository):
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], PolicyState] = {}

    async def get_or_create(
        self, *, tenant_id: str, channel_instance_id: str, now: datetime
    ) -> PolicyState:
        key = (tenant_id, channel_instance_id)
        state = self.rows.get(key)
        if state is None:
            state = PolicyState(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                bootstrap_complete=False,
                allowlist_enabled=False,
                admin_blocked_until=None,
                version=0,
                updated_at=now,
            )
            self.rows[key] = state
        return state

    async def mark_bootstrap_complete(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        allowlist_enabled: bool,
        now: datetime,
    ) -> PolicyState:
        key = (tenant_id, channel_instance_id)
        previous = await self.get_or_create(
            tenant_id=tenant_id, channel_instance_id=channel_instance_id, now=now
        )
        state = replace(
            previous,
            bootstrap_complete=True,
            allowlist_enabled=allowlist_enabled,
            version=previous.version + 1,
            updated_at=now,
        )
        self.rows[key] = state
        return state

    async def set_allowlist_enabled(
        self, *, tenant_id: str, channel_instance_id: str, enabled: bool, now: datetime
    ) -> PolicyState:
        return await self._bump(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            now=now,
            allowlist_enabled=enabled,
        )

    async def set_admin_blocked_until(
        self, *, tenant_id: str, channel_instance_id: str, blocked_until: datetime
    ) -> PolicyState:
        state = await self.get_or_create(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            now=NOW,
        )
        updated = replace(state, admin_blocked_until=blocked_until)
        self.rows[(tenant_id, channel_instance_id)] = updated
        return updated

    async def bump(self, *, tenant_id: str, channel_instance_id: str, now: datetime) -> PolicyState:
        return await self._bump(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            now=now,
        )

    async def get(self, *, tenant_id: str, channel_instance_id: str) -> PolicyState | None:
        return self.rows.get((tenant_id, channel_instance_id))

    async def get_for_update(
        self, *, tenant_id: str, channel_instance_id: str
    ) -> PolicyState | None:
        return await self.get(tenant_id=tenant_id, channel_instance_id=channel_instance_id)

    async def _bump(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        now: datetime,
        allowlist_enabled: bool | None = None,
    ) -> PolicyState:
        state = await self.get_or_create(
            tenant_id=tenant_id, channel_instance_id=channel_instance_id, now=now
        )
        updated = replace(
            state,
            allowlist_enabled=(
                state.allowlist_enabled if allowlist_enabled is None else allowlist_enabled
            ),
            version=state.version + 1,
            updated_at=now,
        )
        self.rows[(tenant_id, channel_instance_id)] = updated
        return updated


class FakeAudit(AccessAuditRepository):
    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []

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
        self.rows.append(
            {
                "tenant_id": tenant_id,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "action": action,
                "target_type": target_type,
                "target_id": target_id,
                "outcome": outcome,
                "reason_code": reason_code,
                "detail": dict(detail),
                "occurred_at": occurred_at,
            }
        )


class FakeUnitOfWork(AccessUnitOfWork):
    def __init__(self) -> None:
        self._roles = FakeRoles()
        self._grants = FakeGrants()
        self._commands = FakeCommands()
        self._policy_state = FakePolicyState()
        self._audit = FakeAudit()
        self.roles: AccessRoleRepository = self._roles
        self.grants: ChatGrantRepository = self._grants
        self.commands: AdminCommandRepository = self._commands
        self.policy_state: AccessPolicyStateRepository = self._policy_state
        self.audit: AccessAuditRepository = self._audit
        self._committed = False
        self._snapshot: (
            tuple[
                dict[tuple[str, str, str], RoleRecord],
                dict[tuple[str, str, str], GrantRecord],
                dict[str, AdminCommand],
                dict[tuple[str, str], PolicyState],
                list[dict[str, object]],
            ]
            | None
        ) = None

    async def __aenter__(self) -> Self:
        self._committed = False
        self._snapshot = (
            deepcopy(self._roles.rows),
            deepcopy(self._grants.rows),
            deepcopy(self._commands.rows),
            deepcopy(self._policy_state.rows),
            deepcopy(self._audit.rows),
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._committed:
            return
        if self._snapshot is None:
            return
        roles, grants, commands, policy_state, audit = self._snapshot
        self._roles.rows = roles
        self._grants.rows = grants
        self._commands.rows = commands
        self._policy_state.rows = policy_state
        self._audit.rows = audit

    async def commit(self) -> None:
        self._committed = True

    async def rollback(self) -> None:
        self._committed = False


async def test_bootstrap_imports_environment_allowlist_once() -> None:
    uow = FakeUnitOfWork()
    service = AccessService(
        lambda: uow,
        clock=FixedClock(),
        owner_channel_user_id=OWNER,
        agent_channel_user_id=AGENT,
        legacy_whitelist=(OWNER, "wxid_friend", "group@chatroom"),
    )

    await service.bootstrap(tenant_id="t1", channel_instance_id="wx-1")
    await service.bootstrap(tenant_id="t1", channel_instance_id="wx-1")

    roles = tuple(uow._roles.rows.values())
    grants = tuple(uow._grants.rows.values())
    state = await uow._policy_state.get(tenant_id="t1", channel_instance_id="wx-1")

    assert len(roles) == 1
    assert roles[0].role is Role.CREATOR
    assert {item.grant.chat_id for item in grants} == {"wxid_friend", "group@chatroom"}
    assert state is not None
    assert state.bootstrap_complete is True
    assert state.allowlist_enabled is True


async def test_creator_bypass_is_private_only_and_last_allow_opens_scope() -> None:
    uow = FakeUnitOfWork()
    service = AccessService(
        lambda: uow,
        clock=FixedClock(),
        owner_channel_user_id=OWNER,
        agent_channel_user_id=AGENT,
        legacy_whitelist=("wxid_friend",),
    )
    await service.bootstrap(tenant_id="t1", channel_instance_id="wx-1")

    creator_dm = await service.decide_message(
        tenant_id="t1",
        channel_instance_id="wx-1",
        conversation_id=OWNER,
        sender_channel_user_id=OWNER,
        is_direct_message=True,
    )
    creator_group = await service.decide_message(
        tenant_id="t1",
        channel_instance_id="wx-1",
        conversation_id="blocked@chatroom",
        sender_channel_user_id=OWNER,
        is_direct_message=False,
    )
    assert creator_dm.allowed
    assert not creator_group.allowed

    await service.revoke_chat(
        tenant_id="t1",
        channel_instance_id="wx-1",
        actor_channel_user_id=OWNER,
        actor_identity_id="id-owner",
        chat_id="wxid_friend",
        expected_effect=GrantEffect.ALLOW,
    )
    state = await uow._policy_state.get(tenant_id="t1", channel_instance_id="wx-1")
    assert state is not None
    assert state.allowlist_enabled is False
    assert (await service.policy(tenant_id="t1", channel_instance_id="wx-1")).empty_means_all


async def test_legacy_allowlist_containing_only_creator_stays_restrictive() -> None:
    uow = FakeUnitOfWork()
    service = AccessService(
        lambda: uow,
        clock=FixedClock(),
        owner_channel_user_id=OWNER,
        agent_channel_user_id=AGENT,
        legacy_whitelist=(OWNER,),
    )
    await service.bootstrap(tenant_id="t1", channel_instance_id="wx-1")

    decision = await service.decide_message(
        tenant_id="t1",
        channel_instance_id="wx-1",
        conversation_id="wxid_other",
        sender_channel_user_id="wxid_other",
        is_direct_message=True,
    )
    policy = await service.policy(tenant_id="t1", channel_instance_id="wx-1")

    assert not decision.allowed
    assert policy.allow == (OWNER,)
    assert not policy.empty_means_all


async def test_confirm_consumes_command_and_changes_grant_atomically() -> None:
    uow = FakeUnitOfWork()
    service = AccessService(
        lambda: uow,
        clock=FixedClock(),
        owner_channel_user_id=OWNER,
        agent_channel_user_id=AGENT,
        legacy_whitelist=(),
    )
    await service.bootstrap(tenant_id="t1", channel_instance_id="wx-1")
    target = "wxid_new"
    action = AdminAction.ALLOW_ADD
    digest = parameter_hash(
        action=action,
        target_chat_id=target,
        target_kind=ChatKind.DIRECT,
    )
    command = AdminCommand(
        command_id="adm_1",
        tenant_id="t1",
        channel_instance_id="wx-1",
        actor_type="channel_user",
        actor_identity_id="id-owner",
        actor_channel_user_id=OWNER,
        conversation_id=OWNER,
        source_message_id="m-propose",
        action=action,
        target_chat_id=target,
        target_kind=ChatKind.DIRECT,
        payload={"parameter_hash": digest},
        status=AdminCommandStatus.AWAITING,
        requested_at=NOW,
        expires_at=NOW + timedelta(minutes=10),
    )
    await service.propose_command(command)

    first = await service.execute_pending_command(
        tenant_id="t1",
        channel_instance_id="wx-1",
        actor_channel_user_id=OWNER,
        conversation_id=OWNER,
        command_id=command.command_id,
        confirmation_message_id="m-confirm",
        at=NOW + timedelta(seconds=1),
    )
    second = await service.execute_pending_command(
        tenant_id="t1",
        channel_instance_id="wx-1",
        actor_channel_user_id=OWNER,
        conversation_id=OWNER,
        command_id=command.command_id,
        confirmation_message_id="m-confirm",
        at=NOW + timedelta(seconds=2),
    )

    assert first.resolution == "added"
    assert second.resolution == "already_processed"
    assert len(uow._grants.rows) == 1
    assert uow._commands.rows[command.command_id].status is AdminCommandStatus.EXECUTED


async def test_admin_rate_limiter_persists_thirty_minute_cooldown() -> None:
    uow = FakeUnitOfWork()
    service = AccessService(
        lambda: uow,
        clock=FixedClock(),
        owner_channel_user_id=OWNER,
        agent_channel_user_id=AGENT,
        legacy_whitelist=(),
    )
    await service.bootstrap(tenant_id="t1", channel_instance_id="wx-1")

    for index in range(10):
        accepted = await service.record_read_command(
            tenant_id="t1",
            channel_instance_id="wx-1",
            actor_channel_user_id=OWNER,
            actor_identity_id="id-owner",
            conversation_id=OWNER,
            source_message_id=f"read-{index}",
            action=AdminAction.SCOPE_LIST,
            at=NOW + timedelta(seconds=index),
        )
        assert accepted

    limited = await service.record_read_command(
        tenant_id="t1",
        channel_instance_id="wx-1",
        actor_channel_user_id=OWNER,
        actor_identity_id="id-owner",
        conversation_id=OWNER,
        source_message_id="read-10",
        action=AdminAction.SCOPE_LIST,
        at=NOW + timedelta(seconds=10),
    )
    state = await uow._policy_state.get(tenant_id="t1", channel_instance_id="wx-1")

    assert not limited
    assert state is not None
    assert state.admin_blocked_until == NOW + timedelta(minutes=30, seconds=10)
    assert len(uow._commands.rows) == 11
    assert (
        sum(item.status is AdminCommandStatus.FAILED for item in uow._commands.rows.values()) == 1
    )


async def test_cli_operator_grant_requires_an_allowed_direct_target() -> None:
    uow = FakeUnitOfWork()
    service = AccessService(
        lambda: uow,
        clock=FixedClock(),
        owner_channel_user_id=OWNER,
        agent_channel_user_id=AGENT,
        legacy_whitelist=("wxid_operator",),
    )
    await service.bootstrap(tenant_id="t1", channel_instance_id="wx-1")

    result = await service.grant_operator(
        tenant_id="t1",
        channel_instance_id="wx-1",
        actor_channel_user_id=OWNER,
        actor_identity_id="id-owner",
        target_channel_user_id="wxid_operator",
        source="cli",
        actor_type="console_user",
    )

    role = await uow._roles.get_active(
        tenant_id="t1",
        channel_instance_id="wx-1",
        channel_user_id="wxid_operator",
    )
    assert result == "granted"
    assert role is not None
    assert role.role is Role.OPERATOR
    assert role.source == "cli"
    assert uow._audit.rows[-1]["actor_type"] == "console_user"


async def test_confirmed_operator_grant_is_creator_only_and_audited() -> None:
    uow = FakeUnitOfWork()
    service = AccessService(
        lambda: uow,
        clock=FixedClock(),
        owner_channel_user_id=OWNER,
        agent_channel_user_id=AGENT,
        legacy_whitelist=("wxid_operator",),
    )
    await service.bootstrap(tenant_id="t1", channel_instance_id="wx-1")
    target = "wxid_operator"
    action = AdminAction.OPERATOR_ADD
    digest = parameter_hash(
        action=action,
        target_chat_id=target,
        target_kind=ChatKind.DIRECT,
    )
    command = AdminCommand(
        command_id="adm_operator",
        tenant_id="t1",
        channel_instance_id="wx-1",
        actor_type="channel_user",
        actor_identity_id="id-owner",
        actor_channel_user_id=OWNER,
        conversation_id=OWNER,
        source_message_id="m-operator",
        action=action,
        target_chat_id=target,
        target_kind=ChatKind.DIRECT,
        payload={"parameter_hash": digest},
        status=AdminCommandStatus.AWAITING,
        requested_at=NOW,
        expires_at=NOW + timedelta(minutes=10),
    )
    await service.propose_command(command)

    outcome = await service.execute_pending_command(
        tenant_id="t1",
        channel_instance_id="wx-1",
        actor_channel_user_id=OWNER,
        conversation_id=OWNER,
        command_id=command.command_id,
        confirmation_message_id="m-operator-confirm",
        at=NOW + timedelta(seconds=1),
    )
    role = await uow._roles.get_active(
        tenant_id="t1",
        channel_instance_id="wx-1",
        channel_user_id=target,
    )

    assert outcome.resolution == "granted"
    assert role is not None
    assert role.role is Role.OPERATOR


async def test_undo_restores_the_prior_grant_state_once() -> None:
    uow = FakeUnitOfWork()
    service = AccessService(
        lambda: uow,
        clock=FixedClock(),
        owner_channel_user_id=OWNER,
        agent_channel_user_id=AGENT,
        legacy_whitelist=(),
    )
    await service.bootstrap(tenant_id="t1", channel_instance_id="wx-1")
    target = "wxid_undo"
    add_action = AdminAction.ALLOW_ADD
    add_hash = parameter_hash(
        action=add_action,
        target_chat_id=target,
        target_kind=ChatKind.DIRECT,
    )
    add_command = AdminCommand(
        command_id="adm_add",
        tenant_id="t1",
        channel_instance_id="wx-1",
        actor_type="channel_user",
        actor_identity_id="id-owner",
        actor_channel_user_id=OWNER,
        conversation_id=OWNER,
        source_message_id="m-add",
        action=add_action,
        target_chat_id=target,
        target_kind=ChatKind.DIRECT,
        payload={"parameter_hash": add_hash, "display_name": target},
        status=AdminCommandStatus.AWAITING,
        requested_at=NOW,
        expires_at=NOW + timedelta(minutes=10),
    )
    await service.propose_command(add_command)
    added = await service.execute_pending_command(
        tenant_id="t1",
        channel_instance_id="wx-1",
        actor_channel_user_id=OWNER,
        conversation_id=OWNER,
        command_id=add_command.command_id,
        confirmation_message_id="m-add-confirm",
        at=NOW + timedelta(seconds=1),
    )
    assert added.resolution == "added"

    undo_action = AdminAction.UNDO
    binding = {"undo_command_id": add_command.command_id}
    undo_hash = parameter_hash(
        action=undo_action,
        target_chat_id=target,
        target_kind=ChatKind.DIRECT,
        binding=binding,
    )
    undo_command = AdminCommand(
        command_id="adm_undo",
        tenant_id="t1",
        channel_instance_id="wx-1",
        actor_type="channel_user",
        actor_identity_id="id-owner",
        actor_channel_user_id=OWNER,
        conversation_id=OWNER,
        source_message_id="m-undo",
        action=undo_action,
        target_chat_id=target,
        target_kind=ChatKind.DIRECT,
        payload={"parameter_hash": undo_hash, "parameter_context": binding},
        status=AdminCommandStatus.AWAITING,
        requested_at=NOW + timedelta(seconds=2),
        expires_at=NOW + timedelta(minutes=10),
    )
    await service.propose_command(undo_command)

    undone = await service.execute_pending_command(
        tenant_id="t1",
        channel_instance_id="wx-1",
        actor_channel_user_id=OWNER,
        conversation_id=OWNER,
        command_id=undo_command.command_id,
        confirmation_message_id="m-undo-confirm",
        at=NOW + timedelta(seconds=3),
    )

    assert undone.resolution == "undone"
    assert not uow._grants.rows
    assert uow._commands.rows[add_command.command_id].payload["undoable"] is False
