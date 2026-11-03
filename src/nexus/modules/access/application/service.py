"""Access control use cases."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta

from nexus.modules.access.application.errors import (
    AccessDeniedError,
    AccessPolicyNotReadyError,
)
from nexus.modules.access.application.ports import (
    AccessDecision,
    AccessHealth,
    AccessPolicySnapshot,
    AccessUnitOfWork,
    AdminCommandExecution,
    GrantRecord,
    PolicyGrant,
    RoleRecord,
)
from nexus.modules.access.domain.command import (
    AdminAction,
    AdminCommand,
    AdminCommandStatus,
    parameter_hash,
)
from nexus.modules.access.domain.roles import Capability, Role, decide
from nexus.modules.access.domain.scope import (
    ChatGrant,
    ChatKind,
    EffectiveScope,
    GrantEffect,
)
from nexus.modules.identity.api import derive_identity_id
from nexus.shared.application.clock import Clock


class AccessService:
    """Role, scope, and policy operations; all mutations are transaction-bound."""

    def __init__(
        self,
        uow_factory: Callable[[], AccessUnitOfWork],
        *,
        clock: Clock,
        owner_channel_user_id: str,
        agent_channel_user_id: str,
        legacy_whitelist: Sequence[str],
        enabled: bool = True,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._owner_channel_user_id = owner_channel_user_id.strip()
        self._agent_channel_user_id = agent_channel_user_id.strip()
        self._enabled = enabled
        self._legacy_whitelist = tuple(
            dict.fromkeys(item.strip() for item in legacy_whitelist if item.strip())
        )

    @property
    def owner_channel_user_id(self) -> str:
        return self._owner_channel_user_id

    async def bootstrap(self, *, tenant_id: str, channel_instance_id: str) -> None:
        """One-time import of the current env allowlist and creator self-healing."""
        now = self._clock.now()
        async with self._uow_factory() as uow:
            state = await uow.policy_state.get_or_create(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                now=now,
            )
            roles_changed = await self._sync_creator(
                uow,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                now=now,
            )

            if not state.bootstrap_complete:
                for chat_id in self._legacy_whitelist:
                    if chat_id == self._owner_channel_user_id:
                        continue
                    if await uow.grants.get_active(
                        tenant_id=tenant_id,
                        channel_instance_id=channel_instance_id,
                        chat_id=chat_id,
                    ):
                        continue
                    await uow.grants.add(
                        grant_id=_new_id("grt"),
                        tenant_id=tenant_id,
                        channel_instance_id=channel_instance_id,
                        grant=ChatGrant(
                            chat_id=chat_id,
                            kind=_kind_for_chat_id(chat_id),
                            effect=GrantEffect.ALLOW,
                        ),
                        display_name=None,
                        source="seed_env",
                        created_by=None,
                        created_at=now,
                    )
                await uow.policy_state.mark_bootstrap_complete(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    allowlist_enabled=bool(self._legacy_whitelist),
                    now=now,
                )
                await uow.audit.append(
                    tenant_id=tenant_id,
                    actor_type="system",
                    actor_id=None,
                    action="access_policy_synced",
                    target_type="channel_instance",
                    target_id=channel_instance_id,
                    outcome="allowed",
                    reason_code="legacy_env_imported",
                    detail={"imported_allow_count": len(self._legacy_whitelist)},
                    occurred_at=now,
                )
            elif roles_changed:
                await uow.policy_state.bump(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    now=now,
                )
            await uow.commit()

    async def role_of(
        self, *, tenant_id: str, channel_instance_id: str, channel_user_id: str
    ) -> Role:
        async with self._uow_factory() as uow:
            record = await uow.roles.get_active(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_id=channel_user_id,
            )
        return Role.MEMBER if record is None else record.role

    async def decide_message(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        conversation_id: str,
        sender_channel_user_id: str,
        is_direct_message: bool,
    ) -> AccessDecision:
        async with self._uow_factory() as uow:
            role_record = await uow.roles.get_active(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_id=sender_channel_user_id,
            )
            state = await uow.policy_state.get_for_update(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
            )
            if state is None or not state.bootstrap_complete:
                raise AccessPolicyNotReadyError("访问策略尚未初始化")
            role = Role.MEMBER if role_record is None else role_record.role
            grants = await uow.grants.list_active(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )

        creator_private_chat = (
            role is Role.CREATOR
            and is_direct_message
            and sender_channel_user_id == self._owner_channel_user_id
            and conversation_id == sender_channel_user_id
        )
        allowed = creator_private_chat or EffectiveScope.evaluate(
            chat_id=conversation_id,
            grants=tuple(record.grant for record in grants),
            allowlist_enabled=state.allowlist_enabled,
        )
        return AccessDecision(
            allowed=allowed,
            role=role,
            reason_code="access_allowed" if allowed else "access_denied",
        )

    async def policy(self, *, tenant_id: str, channel_instance_id: str) -> AccessPolicySnapshot:
        async with self._uow_factory() as uow:
            state = await uow.policy_state.get_for_update(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )
            if state is None or not state.bootstrap_complete:
                raise AccessPolicyNotReadyError(
                    "访问策略尚未初始化",
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                )
            grants = await uow.grants.list_active(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )

        allow = {item.grant.chat_id for item in grants if item.grant.effect is GrantEffect.ALLOW}
        deny = {item.grant.chat_id for item in grants if item.grant.effect is GrantEffect.DENY}
        if self._owner_channel_user_id:
            allow.add(self._owner_channel_user_id)
        return AccessPolicySnapshot(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            version=state.version,
            updated_at=state.updated_at,
            allow=tuple(sorted(allow)),
            deny=tuple(sorted(deny)),
            empty_means_all=not state.allowlist_enabled,
            creator_chat_id=self._owner_channel_user_id or None,
        )

    async def list_grants(
        self, *, tenant_id: str, channel_instance_id: str
    ) -> Sequence[GrantRecord]:
        async with self._uow_factory() as uow:
            return await uow.grants.list_active(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )

    async def record_read_command(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        actor_identity_id: str,
        conversation_id: str,
        source_message_id: str,
        action: AdminAction,
        at: datetime,
    ) -> bool:
        if action not in {AdminAction.HELP, AdminAction.SCOPE_LIST}:
            raise AccessDeniedError("只读命令类型不正确")
        if conversation_id != actor_channel_user_id:
            raise AccessDeniedError("管理命令只允许从操作者私聊发起")
        digest = parameter_hash(
            action=action,
            target_chat_id=None,
            target_kind=None,
        )
        command = AdminCommand(
            command_id=_new_id("adm"),
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            actor_type="channel_user",
            actor_identity_id=actor_identity_id,
            actor_channel_user_id=actor_channel_user_id,
            conversation_id=conversation_id,
            source_message_id=source_message_id,
            action=action,
            target_chat_id=None,
            target_kind=None,
            payload={"parameter_hash": digest},
            status=AdminCommandStatus.EXECUTED,
            requested_at=at,
            expires_at=at + timedelta(seconds=1),
            resolved_at=at,
            resolved_by_message_id=source_message_id,
        )
        async with self._uow_factory() as uow:
            role = await self._role_in_uow(
                uow,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_id=actor_channel_user_id,
            )
            if not decide(role, Capability.CHAT_SCOPE_READ):
                raise AccessDeniedError("当前身份无权查看管理信息")
            existing = await uow.commands.find_by_source(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                source_message_id=source_message_id,
            )
            if existing is not None:
                return existing.status is AdminCommandStatus.EXECUTED
            if await self._record_rate_limit(uow, command, at=at):
                await uow.commit()
                return False
            added = await uow.commands.add(command)
            if not added:
                return False
            await uow.audit.append(
                tenant_id=tenant_id,
                actor_type="channel_user",
                actor_id=actor_identity_id,
                action="admin_command_executed",
                target_type="admin_command",
                target_id=command.command_id,
                outcome="allowed",
                reason_code="read_only",
                detail={"action": action.value},
                occurred_at=at,
            )
            await uow.commit()
        return True

    async def find_pending_command(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        conversation_id: str,
    ) -> AdminCommand | None:
        async with self._uow_factory() as uow:
            return await uow.commands.find_pending(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                actor_channel_user_id=actor_channel_user_id,
                conversation_id=conversation_id,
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
        async with self._uow_factory() as uow:
            return await uow.commands.find_by_confirmation_message(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                actor_channel_user_id=actor_channel_user_id,
                conversation_id=conversation_id,
                confirmation_message_id=confirmation_message_id,
            )

    async def find_latest_undoable_command(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_identity_id: str,
        conversation_id: str,
        since: datetime,
    ) -> AdminCommand | None:
        async with self._uow_factory() as uow:
            return await uow.commands.find_latest_undoable(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                actor_identity_id=actor_identity_id,
                conversation_id=conversation_id,
                since=since,
            )

    async def propose_command(self, command: AdminCommand) -> AdminCommand:
        if not command.action.requires_confirmation:
            raise AccessDeniedError("只允许对写操作建立待确认命令")
        if command.actor_type != "channel_user" or not command.actor_channel_user_id:
            raise AccessDeniedError("当前只允许渠道用户发起管理命令")
        if command.conversation_id != command.actor_channel_user_id:
            raise AccessDeniedError("管理命令只允许从操作者私聊发起")
        if command.target_chat_id is None:
            raise AccessDeniedError("写操作必须绑定明确目标")
        binding = _command_parameter_binding(command.payload)
        expected_hash = parameter_hash(
            action=command.action,
            target_chat_id=command.target_chat_id,
            target_kind=command.target_kind,
            binding=binding,
        )
        if command.payload.get("parameter_hash") != expected_hash:
            raise AccessDeniedError("命令参数校验失败")
        self._assert_safe_target(chat_id=command.target_chat_id)

        async with self._uow_factory() as uow:
            existing = await uow.commands.find_by_source(
                tenant_id=command.tenant_id,
                channel_instance_id=command.channel_instance_id,
                source_message_id=command.source_message_id,
            )
            if existing is not None:
                if existing.payload.get("parameter_hash") != expected_hash:
                    raise AccessDeniedError("同一条消息不能复用不同命令参数")
                return existing

            actor_role = await self._role_in_uow(
                uow,
                tenant_id=command.tenant_id,
                channel_instance_id=command.channel_instance_id,
                channel_user_id=command.actor_channel_user_id,
            )
            if not decide(actor_role, _capability_for_action(command.action)):
                raise AccessDeniedError("当前身份无权执行此管理命令")
            pending = await uow.commands.find_pending(
                tenant_id=command.tenant_id,
                channel_instance_id=command.channel_instance_id,
                actor_channel_user_id=command.actor_channel_user_id,
                conversation_id=command.conversation_id,
            )
            if pending is not None:
                raise AccessDeniedError("请先处理当前待确认命令")
            if await self._record_rate_limit(uow, command, at=command.requested_at):
                failed = replace(
                    command,
                    status=AdminCommandStatus.FAILED,
                    resolution="rate_limited",
                    resolved_at=command.requested_at,
                )
                await uow.commit()
                return failed
            added = await uow.commands.add(command)
            if not added:
                existing = await uow.commands.find_by_source(
                    tenant_id=command.tenant_id,
                    channel_instance_id=command.channel_instance_id,
                    source_message_id=command.source_message_id,
                )
                if existing is None or existing.payload.get("parameter_hash") != expected_hash:
                    raise AccessDeniedError("重复命令与原始参数不一致")
                return existing
            await uow.audit.append(
                tenant_id=command.tenant_id,
                actor_type=command.actor_type,
                actor_id=command.actor_identity_id,
                action="admin_command_proposed",
                target_type="chat",
                target_id=command.target_chat_id,
                outcome="allowed",
                reason_code=None,
                detail={
                    "action": command.action.value,
                    "target_kind": command.target_kind.value
                    if command.target_kind is not None
                    else "",
                    "parameter_hash": expected_hash,
                },
                occurred_at=command.requested_at,
            )
            await uow.commit()
        return command

    async def _record_rate_limit(
        self,
        uow: AccessUnitOfWork,
        command: AdminCommand,
        *,
        at: datetime,
    ) -> bool:
        state = await uow.policy_state.get_for_update(
            tenant_id=command.tenant_id,
            channel_instance_id=command.channel_instance_id,
        )
        if state is None or not state.bootstrap_complete:
            raise AccessPolicyNotReadyError("访问策略尚未初始化")
        blocked = state.admin_blocked_until is not None and at < state.admin_blocked_until
        if not blocked:
            recent = await uow.commands.count_recent(
                tenant_id=command.tenant_id,
                channel_instance_id=command.channel_instance_id,
                since=at - timedelta(minutes=10),
            )
            blocked = recent >= 10
            if blocked:
                await uow.policy_state.set_admin_blocked_until(
                    tenant_id=command.tenant_id,
                    channel_instance_id=command.channel_instance_id,
                    blocked_until=at + timedelta(minutes=30),
                )
        if not blocked:
            return False
        rejected = replace(
            command,
            status=AdminCommandStatus.FAILED,
            resolution="rate_limited",
            resolved_at=at,
        )
        added = await uow.commands.add(rejected)
        if added:
            await uow.audit.append(
                tenant_id=command.tenant_id,
                actor_type=command.actor_type,
                actor_id=command.actor_identity_id,
                action="admin_command_rejected",
                target_type="chat",
                target_id=command.target_chat_id,
                outcome="blocked",
                reason_code="rate_limited",
                detail={"action": command.action.value},
                occurred_at=at,
            )
        return True

    async def cancel_pending_command(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        conversation_id: str,
        command_id: str,
        resolution: str,
        resolution_message_id: str,
        at: datetime,
    ) -> bool:
        if resolution not in {"user_cancelled", "ignored_message"}:
            raise AccessDeniedError("取消原因非法")
        async with self._uow_factory() as uow:
            pending = await uow.commands.find_pending(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                actor_channel_user_id=actor_channel_user_id,
                conversation_id=conversation_id,
            )
            if pending is None or pending.command_id != command_id:
                return False
            await uow.commands.set_status(
                command_id=command_id,
                status=AdminCommandStatus.CANCELLED,
                resolution=resolution,
                resolved_by_message_id=resolution_message_id,
                at=at,
            )
            await uow.audit.append(
                tenant_id=tenant_id,
                actor_type="channel_user",
                actor_id=pending.actor_identity_id,
                action="admin_command_cancelled",
                target_type="chat",
                target_id=pending.target_chat_id,
                outcome="allowed",
                reason_code=resolution,
                detail={"command_id": pending.command_id, "action": pending.action.value},
                occurred_at=at,
            )
            await uow.commit()
        return True

    async def execute_pending_command(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        conversation_id: str,
        command_id: str,
        confirmation_message_id: str,
        at: datetime,
    ) -> AdminCommandExecution:
        async with self._uow_factory() as uow:
            previously_resolved = await uow.commands.find_by_confirmation_message(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                actor_channel_user_id=actor_channel_user_id,
                conversation_id=conversation_id,
                confirmation_message_id=confirmation_message_id,
            )
            if previously_resolved is not None:
                return AdminCommandExecution(
                    action=previously_resolved.action,
                    target_chat_id=previously_resolved.target_chat_id,
                    target_kind=previously_resolved.target_kind,
                    resolution="already_processed",
                )
            pending = await uow.commands.find_pending(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                actor_channel_user_id=actor_channel_user_id,
                conversation_id=conversation_id,
            )
            if pending is None or pending.command_id != command_id:
                return AdminCommandExecution(
                    action=None,
                    target_chat_id=None,
                    target_kind=None,
                    resolution="already_processed",
                )
            if at >= pending.expires_at:
                await uow.commands.set_status(
                    command_id=command_id,
                    status=AdminCommandStatus.EXPIRED,
                    resolution="expired",
                    resolved_by_message_id=confirmation_message_id,
                    at=at,
                )
                await self._audit_command_resolution(
                    uow, pending, action="admin_command_cancelled", resolution="expired", at=at
                )
                await uow.commit()
                return AdminCommandExecution(
                    action=pending.action,
                    target_chat_id=pending.target_chat_id,
                    target_kind=pending.target_kind,
                    resolution="expired",
                )

            actor_role = await self._role_in_uow(
                uow,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_id=actor_channel_user_id,
            )
            if not decide(actor_role, _capability_for_action(pending.action)):
                await uow.commands.set_status(
                    command_id=command_id,
                    status=AdminCommandStatus.CANCELLED,
                    resolution="actor_no_longer_authorized",
                    resolved_by_message_id=confirmation_message_id,
                    at=at,
                )
                await self._audit_command_resolution(
                    uow,
                    pending,
                    action="admin_command_rejected",
                    resolution="actor_no_longer_authorized",
                    at=at,
                )
                await uow.commit()
                return AdminCommandExecution(
                    action=pending.action,
                    target_chat_id=pending.target_chat_id,
                    target_kind=pending.target_kind,
                    resolution="rejected",
                )

            consumed = await uow.commands.consume(
                command_id=command_id,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                actor_channel_user_id=actor_channel_user_id,
                conversation_id=conversation_id,
                confirmation_message_id=confirmation_message_id,
                now=at,
            )
            if consumed is None:
                return AdminCommandExecution(
                    action=pending.action,
                    target_chat_id=pending.target_chat_id,
                    target_kind=pending.target_kind,
                    resolution="already_processed",
                )
            expected_hash = parameter_hash(
                action=consumed.action,
                target_chat_id=consumed.target_chat_id,
                target_kind=consumed.target_kind,
                binding=_command_parameter_binding(consumed.payload),
            )
            if consumed.payload.get("parameter_hash") != expected_hash:
                await uow.commands.set_status(
                    command_id=command_id,
                    status=AdminCommandStatus.FAILED,
                    resolution="parameter_hash_mismatch",
                    resolved_by_message_id=confirmation_message_id,
                    at=at,
                )
                await self._audit_command_resolution(
                    uow,
                    consumed,
                    action="admin_command_rejected",
                    resolution="parameter_hash_mismatch",
                    at=at,
                )
                await uow.commit()
                return AdminCommandExecution(
                    action=consumed.action,
                    target_chat_id=consumed.target_chat_id,
                    target_kind=consumed.target_kind,
                    resolution="rejected",
                )
            if consumed.target_chat_id is None:
                raise AccessDeniedError("管理命令缺少目标")
            before_grant = (
                await uow.grants.get_active(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    chat_id=consumed.target_chat_id,
                )
                if consumed.action.is_grant_change
                else None
            )
            before_state = await uow.policy_state.get(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )
            if consumed.action.is_grant_change:
                resolution = await self._apply_grant_command(
                    uow,
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    actor_identity_id=consumed.actor_identity_id,
                    action=consumed.action,
                    chat_id=consumed.target_chat_id,
                    kind=consumed.target_kind,
                    display_name=str(consumed.payload.get("display_name") or "") or None,
                    source="command",
                    actor_type="channel_user",
                    at=at,
                )
            elif consumed.action.is_role_change:
                resolution = await self._apply_operator_command(
                    uow,
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    actor_identity_id=consumed.actor_identity_id,
                    action=consumed.action,
                    target_channel_user_id=consumed.target_chat_id,
                    at=at,
                )
            elif consumed.action is AdminAction.UNDO:
                resolution = await self._undo_grant_command(
                    uow,
                    command=consumed,
                    actor_identity_id=consumed.actor_identity_id,
                    at=at,
                )
            else:
                raise AccessDeniedError("当前命令类型不能执行写操作")
            if consumed.action.is_grant_change:
                after_grant = await uow.grants.get_active(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    chat_id=consumed.target_chat_id,
                )
                after_state = await uow.policy_state.get(
                    tenant_id=tenant_id, channel_instance_id=channel_instance_id
                )
                await uow.commands.update_payload(
                    command_id=consumed.command_id,
                    payload={
                        **consumed.payload,
                        "undoable": resolution in {"added", "removed"},
                        "before_effect": (
                            before_grant.grant.effect.value if before_grant is not None else None
                        ),
                        "before_kind": (
                            before_grant.grant.kind.value if before_grant is not None else None
                        ),
                        "before_display_name": (
                            before_grant.display_name if before_grant is not None else None
                        ),
                        "before_source": (
                            before_grant.source if before_grant is not None else None
                        ),
                        "before_created_by": (
                            before_grant.created_by if before_grant is not None else None
                        ),
                        "before_allowlist_enabled": (
                            before_state.allowlist_enabled if before_state is not None else False
                        ),
                        "after_grant_id": (
                            after_grant.grant_id if after_grant is not None else None
                        ),
                        "after_allowlist_enabled": (
                            after_state.allowlist_enabled if after_state is not None else False
                        ),
                        "policy_version_after": (
                            after_state.version if after_state is not None else -1
                        ),
                    },
                )
            await uow.commands.set_status(
                command_id=command_id,
                status=AdminCommandStatus.EXECUTED,
                resolution=resolution,
                resolved_by_message_id=confirmation_message_id,
                at=at,
            )
            await self._audit_command_resolution(
                uow,
                consumed,
                action="admin_command_executed",
                resolution=resolution,
                at=at,
            )
            await uow.commit()
        return AdminCommandExecution(
            action=pending.action,
            target_chat_id=pending.target_chat_id,
            target_kind=pending.target_kind,
            resolution=resolution,
        )

    async def health(self, *, tenant_id: str, channel_instance_id: str) -> AccessHealth:
        async with self._uow_factory() as uow:
            grants = await uow.grants.list_active(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )
            owner = (
                await uow.roles.get_active(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    channel_user_id=self._owner_channel_user_id,
                )
                if self._owner_channel_user_id
                else None
            )
            pending = await uow.commands.count_pending(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )
        return AccessHealth(
            enabled=self._enabled,
            owner_bound=owner is not None and owner.role is Role.CREATOR,
            allow_count=sum(item.grant.effect is GrantEffect.ALLOW for item in grants),
            deny_count=sum(item.grant.effect is GrantEffect.DENY for item in grants),
            pending_commands=pending,
        )

    async def grant_chat(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        actor_identity_id: str,
        chat_id: str,
        kind: ChatKind,
        effect: GrantEffect,
        display_name: str | None = None,
        source: str = "command",
        actor_type: str = "channel_user",
    ) -> str:
        capability = (
            Capability.CHAT_SCOPE_ALLOW
            if effect is GrantEffect.ALLOW
            else Capability.CHAT_SCOPE_DENY
        )
        now = self._clock.now()
        async with self._uow_factory() as uow:
            actor_role = await self._role_in_uow(
                uow,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_id=actor_channel_user_id,
            )
            if not decide(actor_role, capability):
                raise AccessDeniedError("当前身份无权修改会话名单")
            self._assert_safe_target(chat_id=chat_id)
            resolution = await self._apply_grant_command(
                uow,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                actor_identity_id=actor_identity_id,
                chat_id=chat_id,
                action=(
                    AdminAction.ALLOW_ADD if effect is GrantEffect.ALLOW else AdminAction.DENY_ADD
                ),
                kind=kind,
                display_name=display_name,
                source=source,
                actor_type=actor_type,
                at=now,
            )
            if resolution != "already_present":
                await uow.commit()
        return resolution

    async def revoke_chat(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        actor_identity_id: str,
        chat_id: str,
        expected_effect: GrantEffect,
        actor_type: str = "channel_user",
    ) -> str:
        capability = (
            Capability.CHAT_SCOPE_REVOKE
            if expected_effect is GrantEffect.ALLOW
            else Capability.CHAT_SCOPE_UNDENY
        )
        now = self._clock.now()
        async with self._uow_factory() as uow:
            actor_role = await self._role_in_uow(
                uow,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_id=actor_channel_user_id,
            )
            if not decide(actor_role, capability):
                raise AccessDeniedError("当前身份无权修改会话名单")
            self._assert_safe_target(chat_id=chat_id)
            resolution = await self._apply_grant_command(
                uow,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                actor_identity_id=actor_identity_id,
                chat_id=chat_id,
                action=(
                    AdminAction.ALLOW_REMOVE
                    if expected_effect is GrantEffect.ALLOW
                    else AdminAction.DENY_REMOVE
                ),
                kind=None,
                display_name=None,
                source="command",
                actor_type=actor_type,
                at=now,
            )
            if resolution == "removed":
                await uow.commit()
        return resolution

    async def grant_operator(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        actor_identity_id: str,
        target_channel_user_id: str,
        at: datetime | None = None,
        source: str = "command",
        actor_type: str = "channel_user",
    ) -> str:
        now = at or self._clock.now()
        async with self._uow_factory() as uow:
            actor_role = await self._role_in_uow(
                uow,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_id=actor_channel_user_id,
            )
            if not decide(actor_role, Capability.ROLE_GRANT):
                raise AccessDeniedError("只有创造者能授予管理员角色")
            resolution = await self._apply_operator_command(
                uow,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                actor_identity_id=actor_identity_id,
                action=AdminAction.OPERATOR_ADD,
                target_channel_user_id=target_channel_user_id,
                at=now,
                source=source,
                actor_type=actor_type,
            )
            if resolution != "already_present":
                await uow.commit()
        return resolution

    async def revoke_operator(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        actor_identity_id: str,
        target_channel_user_id: str,
        at: datetime | None = None,
        actor_type: str = "channel_user",
    ) -> str:
        now = at or self._clock.now()
        async with self._uow_factory() as uow:
            actor_role = await self._role_in_uow(
                uow,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_id=actor_channel_user_id,
            )
            if not decide(actor_role, Capability.ROLE_GRANT):
                raise AccessDeniedError("只有创造者能撤销管理员角色")
            resolution = await self._apply_operator_command(
                uow,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                actor_identity_id=actor_identity_id,
                action=AdminAction.OPERATOR_REMOVE,
                target_channel_user_id=target_channel_user_id,
                at=now,
                actor_type=actor_type,
            )
            if resolution == "removed":
                await uow.commit()
        return resolution

    async def export_policy_for_cli(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        actor_identity_id: str,
    ) -> dict[str, object]:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            actor_role = await self._role_in_uow(
                uow,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_id=actor_channel_user_id,
            )
            if actor_role is not Role.CREATOR:
                raise AccessDeniedError("只有创造者能导出访问策略")
            state = await uow.policy_state.get(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )
            if state is None or not state.bootstrap_complete:
                raise AccessPolicyNotReadyError("访问策略尚未初始化")
            grants = await uow.grants.list_active(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )
            payload: dict[str, object] = {
                "schema_version": 1,
                "tenant_id": tenant_id,
                "channel_instance_id": channel_instance_id,
                "allowlist_enabled": state.allowlist_enabled,
                "grants": [
                    {
                        "chat_id": item.grant.chat_id,
                        "kind": item.grant.kind.value,
                        "effect": item.grant.effect.value,
                        "display_name": item.display_name,
                    }
                    for item in grants
                ],
            }
            await uow.audit.append(
                tenant_id=tenant_id,
                actor_type="console_user",
                actor_id=actor_identity_id,
                action="admin_command_executed",
                target_type="access_policy",
                target_id=channel_instance_id,
                outcome="allowed",
                reason_code="policy_exported",
                detail={"grant_count": len(grants)},
                occurred_at=now,
            )
            await uow.commit()
        return payload

    async def replace_policy_from_cli(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_channel_user_id: str,
        actor_identity_id: str,
        grants: Sequence[PolicyGrant],
        allowlist_enabled: bool,
    ) -> int:
        chat_ids = [item.grant.chat_id for item in grants]
        if len(chat_ids) != len(set(chat_ids)):
            raise AccessDeniedError("导入策略包含重复 chat_id")
        if not allowlist_enabled and any(item.grant.effect is GrantEffect.ALLOW for item in grants):
            raise AccessDeniedError("白名单模式关闭时不能包含 allow 项")
        for item in grants:
            self._assert_safe_target(chat_id=item.grant.chat_id)

        now = self._clock.now()
        async with self._uow_factory() as uow:
            actor_role = await self._role_in_uow(
                uow,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_id=actor_channel_user_id,
            )
            if actor_role is not Role.CREATOR:
                raise AccessDeniedError("只有创造者能导入访问策略")
            state = await uow.policy_state.get_for_update(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )
            if state is None or not state.bootstrap_complete:
                raise AccessPolicyNotReadyError("访问策略尚未初始化")
            current = await uow.grants.list_active(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )
            for record in current:
                await uow.grants.revoke(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    chat_id=record.grant.chat_id,
                    by=actor_identity_id,
                    at=now,
                )
            for entry in grants:
                await uow.grants.add(
                    grant_id=_new_id("grt"),
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    grant=entry.grant,
                    display_name=entry.display_name,
                    source="cli",
                    created_by=actor_identity_id,
                    created_at=now,
                )
            if state.allowlist_enabled != allowlist_enabled:
                await uow.policy_state.set_allowlist_enabled(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    enabled=allowlist_enabled,
                    now=now,
                )
            else:
                await uow.policy_state.bump(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    now=now,
                )
            await uow.audit.append(
                tenant_id=tenant_id,
                actor_type="console_user",
                actor_id=actor_identity_id,
                action="access_policy_synced",
                target_type="access_policy",
                target_id=channel_instance_id,
                outcome="allowed",
                reason_code="policy_imported",
                detail={"grant_count": len(grants)},
                occurred_at=now,
            )
            await uow.commit()
        return len(grants)

    async def _sync_creator(
        self,
        uow: AccessUnitOfWork,
        *,
        tenant_id: str,
        channel_instance_id: str,
        now: datetime,
    ) -> bool:
        bootstrap_roles = await uow.roles.list_active(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            source="bootstrap",
        )
        changed = False
        for record in bootstrap_roles:
            if record.channel_user_id != self._owner_channel_user_id:
                await uow.roles.revoke(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    channel_user_id=record.channel_user_id,
                    at=now,
                )
                await uow.audit.append(
                    tenant_id=tenant_id,
                    actor_type="system",
                    actor_id=None,
                    action="access_role_revoked",
                    target_type="channel_user",
                    target_id=record.channel_user_id,
                    outcome="allowed",
                    reason_code="creator_env_changed",
                    detail={"role": Role.CREATOR.value},
                    occurred_at=now,
                )
                changed = True

        if not self._owner_channel_user_id:
            return changed

        current = await uow.roles.get_active(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            channel_user_id=self._owner_channel_user_id,
        )
        if current is not None and current.role is Role.CREATOR and current.source == "bootstrap":
            return changed
        if current is not None:
            await uow.roles.revoke(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_id=self._owner_channel_user_id,
                at=now,
            )
        identity_id = derive_identity_id(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            channel_user_id=self._owner_channel_user_id,
        )
        await uow.roles.add(
            RoleRecord(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                channel_user_id=self._owner_channel_user_id,
                identity_id=identity_id,
                role=Role.CREATOR,
                source="bootstrap",
                granted_by=None,
                granted_at=now,
            )
        )
        await uow.audit.append(
            tenant_id=tenant_id,
            actor_type="system",
            actor_id=None,
            action="access_role_granted",
            target_type="channel_user",
            target_id=self._owner_channel_user_id,
            outcome="allowed",
            reason_code="creator_bootstrap",
            detail={"role": Role.CREATOR.value, "identity_id": identity_id},
            occurred_at=now,
        )
        return True

    async def _role_in_uow(
        self,
        uow: AccessUnitOfWork,
        *,
        tenant_id: str,
        channel_instance_id: str,
        channel_user_id: str,
    ) -> Role:
        record = await uow.roles.get_active(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            channel_user_id=channel_user_id,
        )
        return Role.MEMBER if record is None else record.role

    def _assert_safe_target(self, *, chat_id: str) -> None:
        if chat_id == self._owner_channel_user_id:
            raise AccessDeniedError("不能通过名单命令修改创造者")
        if chat_id == self._agent_channel_user_id:
            raise AccessDeniedError("不能把 Agent 自己加入或移出名单")

    async def _append_grant_audit(
        self,
        uow: AccessUnitOfWork,
        *,
        tenant_id: str,
        actor_identity_id: str,
        action: str,
        chat_id: str,
        now: datetime,
        actor_type: str = "channel_user",
        **detail: str,
    ) -> None:
        await uow.audit.append(
            tenant_id=tenant_id,
            actor_type="channel_user",
            actor_id=actor_identity_id,
            action=action,
            target_type="chat",
            target_id=chat_id,
            outcome="allowed",
            reason_code=None,
            detail=detail,
            occurred_at=now,
        )

    async def _apply_operator_command(
        self,
        uow: AccessUnitOfWork,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_identity_id: str,
        action: AdminAction,
        target_channel_user_id: str,
        at: datetime,
        source: str = "command",
        actor_type: str = "channel_user",
    ) -> str:
        self._assert_safe_target(chat_id=target_channel_user_id)
        current = await uow.roles.get_active(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            channel_user_id=target_channel_user_id,
        )
        if action is AdminAction.OPERATOR_ADD:
            if current is not None and current.role is Role.OPERATOR:
                return "already_present"
            if current is not None and current.role is Role.CREATOR:
                raise AccessDeniedError("不能通过命令修改创造者")
            state = await uow.policy_state.get(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )
            if state is None or not state.bootstrap_complete:
                raise AccessPolicyNotReadyError("访问策略尚未初始化")
            grants = await uow.grants.list_active(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )
            if not EffectiveScope.evaluate(
                chat_id=target_channel_user_id,
                grants=tuple(item.grant for item in grants),
                allowlist_enabled=state.allowlist_enabled,
            ):
                raise AccessDeniedError("授予 operator 前，必须先允许该私聊会话")
            if current is not None:
                await uow.roles.revoke(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    channel_user_id=target_channel_user_id,
                    at=at,
                )
            await uow.roles.add(
                RoleRecord(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    channel_user_id=target_channel_user_id,
                    identity_id=derive_identity_id(
                        tenant_id=tenant_id,
                        channel_instance_id=channel_instance_id,
                        channel_user_id=target_channel_user_id,
                    ),
                    role=Role.OPERATOR,
                    source=source,
                    granted_by=actor_identity_id,
                    granted_at=at,
                )
            )
            await uow.audit.append(
                tenant_id=tenant_id,
                actor_type=actor_type,
                actor_id=actor_identity_id,
                action="access_role_granted",
                target_type="channel_user",
                target_id=target_channel_user_id,
                outcome="allowed",
                reason_code="operator_granted",
                detail={"role": Role.OPERATOR.value},
                occurred_at=at,
            )
            return "granted"

        if action is not AdminAction.OPERATOR_REMOVE:
            raise AccessDeniedError("无效的角色操作")
        if current is None or current.role is not Role.OPERATOR:
            return "not_present"
        await uow.roles.revoke(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            channel_user_id=target_channel_user_id,
            at=at,
        )
        await uow.audit.append(
            tenant_id=tenant_id,
            actor_type=actor_type,
            actor_id=actor_identity_id,
            action="access_role_revoked",
            target_type="channel_user",
            target_id=target_channel_user_id,
            outcome="allowed",
            reason_code="operator_revoked",
            detail={"role": Role.OPERATOR.value},
            occurred_at=at,
        )
        return "removed"

    async def _apply_grant_command(
        self,
        uow: AccessUnitOfWork,
        *,
        tenant_id: str,
        channel_instance_id: str,
        actor_identity_id: str,
        action: AdminAction,
        chat_id: str,
        kind: ChatKind | None,
        display_name: str | None,
        source: str,
        actor_type: str,
        at: datetime,
    ) -> str:
        self._assert_safe_target(chat_id=chat_id)
        state = await uow.policy_state.get_for_update(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
        )
        if state is None or not state.bootstrap_complete:
            raise AccessPolicyNotReadyError("访问策略尚未初始化")
        current = await uow.grants.get_active(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            chat_id=chat_id,
        )
        if action in {AdminAction.ALLOW_ADD, AdminAction.DENY_ADD}:
            if kind is None:
                raise AccessDeniedError("添加会话权限时必须提供 direct/group 类型")
            effect = GrantEffect.ALLOW if action is AdminAction.ALLOW_ADD else GrantEffect.DENY
            if current is not None and current.grant.effect is effect:
                return "already_present"
            if current is not None:
                await uow.grants.revoke(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    chat_id=chat_id,
                    by=actor_identity_id,
                    at=at,
                )
                await self._append_grant_audit(
                    uow,
                    tenant_id=tenant_id,
                    actor_identity_id=actor_identity_id,
                    action="access_grant_revoked",
                    chat_id=chat_id,
                    now=at,
                    actor_type=actor_type,
                    previous_effect=current.grant.effect.value,
                )
            await uow.grants.add(
                grant_id=_new_id("grt"),
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                grant=ChatGrant(chat_id=chat_id, kind=kind, effect=effect),
                display_name=display_name,
                source=source,
                created_by=actor_identity_id,
                created_at=at,
            )
            if effect is GrantEffect.ALLOW and not state.allowlist_enabled:
                await uow.policy_state.set_allowlist_enabled(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    enabled=True,
                    now=at,
                )
            else:
                await uow.policy_state.bump(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    now=at,
                )
            await self._append_grant_audit(
                uow,
                tenant_id=tenant_id,
                actor_identity_id=actor_identity_id,
                action="access_grant_added",
                chat_id=chat_id,
                now=at,
                actor_type=actor_type,
                effect=effect.value,
            )
            return "added"

        expected_effect = (
            GrantEffect.ALLOW if action is AdminAction.ALLOW_REMOVE else GrantEffect.DENY
        )
        if current is None or current.grant.effect is not expected_effect:
            return "not_present"
        await uow.grants.revoke(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            chat_id=chat_id,
            by=actor_identity_id,
            at=at,
        )
        remaining = await uow.grants.list_active(
            tenant_id=tenant_id, channel_instance_id=channel_instance_id
        )
        if (
            expected_effect is GrantEffect.ALLOW
            and state.allowlist_enabled
            and not any(item.grant.effect is GrantEffect.ALLOW for item in remaining)
        ):
            await uow.policy_state.set_allowlist_enabled(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                enabled=False,
                now=at,
            )
        else:
            await uow.policy_state.bump(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                now=at,
            )
        await self._append_grant_audit(
            uow,
            tenant_id=tenant_id,
            actor_identity_id=actor_identity_id,
            action="access_grant_revoked",
            chat_id=chat_id,
            now=at,
            actor_type=actor_type,
            previous_effect=expected_effect.value,
        )
        return "removed"

    async def _audit_command_resolution(
        self,
        uow: AccessUnitOfWork,
        command: AdminCommand,
        *,
        action: str,
        resolution: str,
        at: datetime,
    ) -> None:
        await uow.audit.append(
            tenant_id=command.tenant_id,
            actor_type="channel_user",
            actor_id=command.actor_identity_id,
            action=action,
            target_type="channel_user" if command.action.is_role_change else "chat",
            target_id=command.target_chat_id,
            outcome="allowed" if action != "admin_command_rejected" else "blocked",
            reason_code=resolution,
            detail={"command_id": command.command_id, "action": command.action.value},
            occurred_at=at,
        )

    async def _undo_grant_command(
        self,
        uow: AccessUnitOfWork,
        *,
        command: AdminCommand,
        actor_identity_id: str,
        at: datetime,
    ) -> str:
        binding = _command_parameter_binding(command.payload)
        original_id = binding.get("undo_command_id") if binding is not None else None
        original = await uow.commands.get(command_id=original_id or "")
        if (
            original is None
            or original.status is not AdminCommandStatus.EXECUTED
            or original.actor_identity_id != actor_identity_id
            or original.payload.get("undoable") is not True
            or original.payload.get("undone_by")
        ):
            return "not_undoable"

        chat_id = original.target_chat_id
        if chat_id is None:
            return "not_undoable"
        state = await uow.policy_state.get_for_update(
            tenant_id=command.tenant_id,
            channel_instance_id=command.channel_instance_id,
        )
        expected_version = original.payload.get("policy_version_after")
        expected_after_mode = original.payload.get("after_allowlist_enabled")
        if (
            state is None
            or not isinstance(expected_version, int)
            or not isinstance(expected_after_mode, bool)
            or state.version != expected_version
            or state.allowlist_enabled != expected_after_mode
        ):
            await uow.commands.update_payload(
                command_id=original.command_id,
                payload={**original.payload, "undoable": False, "undo_failed": "state_changed"},
            )
            return "state_changed"

        current = await uow.grants.get_active(
            tenant_id=command.tenant_id,
            channel_instance_id=command.channel_instance_id,
            chat_id=chat_id,
        )
        if current is None:
            if original.payload.get("after_grant_id") is not None:
                await uow.commands.update_payload(
                    command_id=original.command_id,
                    payload={
                        **original.payload,
                        "undoable": False,
                        "undo_failed": "grant_changed",
                    },
                )
                return "state_changed"
        elif current.grant_id != original.payload.get("after_grant_id"):
            await uow.commands.update_payload(
                command_id=original.command_id,
                payload={
                    **original.payload,
                    "undoable": False,
                    "undo_failed": "grant_changed",
                },
            )
            return "state_changed"

        if current is not None:
            await uow.grants.revoke(
                tenant_id=command.tenant_id,
                channel_instance_id=command.channel_instance_id,
                chat_id=chat_id,
                by=actor_identity_id,
                at=at,
            )
            await self._append_grant_audit(
                uow,
                tenant_id=command.tenant_id,
                actor_identity_id=actor_identity_id,
                action="access_grant_revoked",
                chat_id=chat_id,
                now=at,
                reason="undo",
            )

        before_effect = original.payload.get("before_effect")
        if isinstance(before_effect, str):
            before_kind = original.payload.get("before_kind")
            before_source = original.payload.get("before_source")
            if not isinstance(before_kind, str) or not isinstance(before_source, str):
                raise AccessDeniedError("撤销快照不完整")
            kind = ChatKind(before_kind)
            effect = GrantEffect(before_effect)
            await uow.grants.add(
                grant_id=_new_id("grt"),
                tenant_id=command.tenant_id,
                channel_instance_id=command.channel_instance_id,
                grant=ChatGrant(chat_id=chat_id, kind=kind, effect=effect),
                display_name=(str(original.payload.get("before_display_name") or "") or None),
                source=before_source,
                created_by=(str(original.payload.get("before_created_by") or "") or None),
                created_at=at,
            )
            await self._append_grant_audit(
                uow,
                tenant_id=command.tenant_id,
                actor_identity_id=actor_identity_id,
                action="access_grant_added",
                chat_id=chat_id,
                now=at,
                effect=effect.value,
                reason="undo",
            )

        before_mode = original.payload.get("before_allowlist_enabled")
        if not isinstance(before_mode, bool):
            raise AccessDeniedError("撤销快照缺少白名单模式")
        if before_mode != state.allowlist_enabled:
            await uow.policy_state.set_allowlist_enabled(
                tenant_id=command.tenant_id,
                channel_instance_id=command.channel_instance_id,
                enabled=before_mode,
                now=at,
            )
        else:
            await uow.policy_state.bump(
                tenant_id=command.tenant_id,
                channel_instance_id=command.channel_instance_id,
                now=at,
            )
        await uow.commands.update_payload(
            command_id=original.command_id,
            payload={
                **original.payload,
                "undoable": False,
                "undone_by": command.command_id,
            },
        )
        return "undone"


def _kind_for_chat_id(chat_id: str) -> ChatKind:
    return ChatKind.GROUP if chat_id.endswith("@chatroom") else ChatKind.DIRECT


def _capability_for_action(action: AdminAction) -> Capability:
    capabilities = {
        AdminAction.ALLOW_ADD: Capability.CHAT_SCOPE_ALLOW,
        AdminAction.ALLOW_REMOVE: Capability.CHAT_SCOPE_REVOKE,
        AdminAction.DENY_ADD: Capability.CHAT_SCOPE_DENY,
        AdminAction.DENY_REMOVE: Capability.CHAT_SCOPE_UNDENY,
        AdminAction.SCOPE_LIST: Capability.CHAT_SCOPE_READ,
        AdminAction.OPERATOR_ADD: Capability.ROLE_GRANT,
        AdminAction.OPERATOR_REMOVE: Capability.ROLE_GRANT,
        AdminAction.UNDO: Capability.ROLE_GRANT,
        AdminAction.POLICY_EXPORT: Capability.CHAT_SCOPE_READ,
        AdminAction.POLICY_IMPORT: Capability.CHAT_SCOPE_ALLOW,
    }
    return capabilities[action]


def _command_parameter_binding(payload: Mapping[str, object]) -> Mapping[str, str] | None:
    raw = payload.get("parameter_context")
    if raw is None:
        return None
    if not isinstance(raw, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in raw.items()
    ):
        raise AccessDeniedError("命令绑定参数格式非法")
    return raw


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


__all__ = ["AccessService"]
