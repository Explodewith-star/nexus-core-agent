"""Admin command state and deterministic parameter binding."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from nexus.modules.access.domain.scope import ChatKind


class AdminAction(StrEnum):
    ALLOW_ADD = "allow_add"
    ALLOW_REMOVE = "allow_remove"
    DENY_ADD = "deny_add"
    DENY_REMOVE = "deny_remove"
    SCOPE_LIST = "scope_list"
    HELP = "help"
    OPERATOR_ADD = "operator_add"
    OPERATOR_REMOVE = "operator_remove"
    UNDO = "undo"
    POLICY_EXPORT = "policy_export"
    POLICY_IMPORT = "policy_import"

    @property
    def requires_confirmation(self) -> bool:
        return self not in {AdminAction.SCOPE_LIST, AdminAction.HELP, AdminAction.POLICY_EXPORT}

    @property
    def is_role_change(self) -> bool:
        return self in {AdminAction.OPERATOR_ADD, AdminAction.OPERATOR_REMOVE}

    @property
    def is_grant_change(self) -> bool:
        return self in {
            AdminAction.ALLOW_ADD,
            AdminAction.ALLOW_REMOVE,
            AdminAction.DENY_ADD,
            AdminAction.DENY_REMOVE,
        }


class AdminCommandStatus(StrEnum):
    PROPOSED = "proposed"
    AWAITING = "awaiting"
    EXECUTED = "executed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    FAILED = "failed"


@dataclass(frozen=True, kw_only=True)
class AdminCommand:
    command_id: str
    tenant_id: str
    channel_instance_id: str
    actor_type: str
    actor_identity_id: str
    actor_channel_user_id: str | None
    conversation_id: str
    source_message_id: str
    action: AdminAction
    target_chat_id: str | None
    target_kind: ChatKind | None
    payload: dict[str, object]
    status: AdminCommandStatus
    requested_at: datetime
    expires_at: datetime
    resolved_at: datetime | None = None
    resolution: str | None = None
    resolved_by_message_id: str | None = None


def parameter_hash(
    *,
    action: AdminAction,
    target_chat_id: str | None,
    target_kind: ChatKind | None,
    binding: Mapping[str, str] | None = None,
) -> str:
    parameters: dict[str, object] = {
        "action": action.value,
        "target_chat_id": target_chat_id,
        "target_kind": target_kind.value if target_kind is not None else None,
    }
    if binding:
        parameters["binding"] = dict(binding)
    normalized = json.dumps(parameters, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
