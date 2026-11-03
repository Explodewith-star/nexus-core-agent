"""Stable public API for the access module."""

from __future__ import annotations

from nexus.modules.access.application.admin_commands import (
    AccessAdminGate,
    AccessAdminPort,
    AdminIntercept,
    AdminMessageContext,
    ChatTarget,
    ChatTargetResolver,
)
from nexus.modules.access.application.errors import (
    AccessDeniedError,
    AccessPolicyNotReadyError,
    AccessStoreUnavailableError,
)
from nexus.modules.access.application.ports import (
    AccessControl,
    AccessDecision,
    AccessHealth,
    AccessPolicySnapshot,
    AccessUnitOfWork,
    AdminCommandExecution,
    PolicyGrant,
)
from nexus.modules.access.application.service import AccessService
from nexus.modules.access.domain.command import (
    AdminAction,
    AdminCommand,
    AdminCommandStatus,
)
from nexus.modules.access.domain.roles import Capability, Role, capability_matrix, decide
from nexus.modules.access.domain.scope import ChatGrant, ChatKind, EffectiveScope, GrantEffect

__all__ = [
    "AccessAdminGate",
    "AccessAdminPort",
    "AccessControl",
    "AccessDecision",
    "AccessDeniedError",
    "AccessHealth",
    "AccessPolicyNotReadyError",
    "AccessPolicySnapshot",
    "AccessService",
    "AccessStoreUnavailableError",
    "AccessUnitOfWork",
    "AdminAction",
    "AdminCommand",
    "AdminCommandExecution",
    "AdminCommandStatus",
    "AdminIntercept",
    "AdminMessageContext",
    "Capability",
    "ChatGrant",
    "ChatKind",
    "ChatTarget",
    "ChatTargetResolver",
    "EffectiveScope",
    "GrantEffect",
    "PolicyGrant",
    "Role",
    "capability_matrix",
    "decide",
]
