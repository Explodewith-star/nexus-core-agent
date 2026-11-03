"""Closed role and capability model."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType


class Role(StrEnum):
    CREATOR = "creator"
    OPERATOR = "operator"
    MEMBER = "member"


class Capability(StrEnum):
    CHAT_SCOPE_READ = "chat.scope.read"
    CHAT_SCOPE_ALLOW = "chat.scope.allow"
    CHAT_SCOPE_REVOKE = "chat.scope.revoke"
    CHAT_SCOPE_DENY = "chat.scope.deny"
    CHAT_SCOPE_UNDENY = "chat.scope.undeny"
    ROLE_GRANT = "role.grant"
    ROLE_BIND_CREATOR = "role.bind_creator"


_CAPABILITIES: Mapping[Role, frozenset[Capability]] = MappingProxyType(
    {
        Role.CREATOR: frozenset(
            {
                Capability.CHAT_SCOPE_READ,
                Capability.CHAT_SCOPE_ALLOW,
                Capability.CHAT_SCOPE_REVOKE,
                Capability.CHAT_SCOPE_DENY,
                Capability.CHAT_SCOPE_UNDENY,
                Capability.ROLE_GRANT,
            }
        ),
        Role.OPERATOR: frozenset(
            {
                Capability.CHAT_SCOPE_READ,
                Capability.CHAT_SCOPE_ALLOW,
                Capability.CHAT_SCOPE_REVOKE,
                Capability.CHAT_SCOPE_DENY,
                Capability.CHAT_SCOPE_UNDENY,
            }
        ),
        Role.MEMBER: frozenset(),
    }
)


def capability_matrix() -> Mapping[Role, frozenset[Capability]]:
    return _CAPABILITIES


def decide(role: Role, capability: Capability) -> bool:
    """Return whether ``role`` has ``capability``; unknown values fail closed."""
    return capability in _CAPABILITIES.get(role, frozenset())
