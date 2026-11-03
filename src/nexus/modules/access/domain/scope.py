"""Allow/deny scope rules."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum


class ChatKind(StrEnum):
    DIRECT = "direct"
    GROUP = "group"


class GrantEffect(StrEnum):
    ALLOW = "allow"
    DENY = "deny"


@dataclass(frozen=True, kw_only=True)
class ChatGrant:
    chat_id: str
    kind: ChatKind
    effect: GrantEffect


class EffectiveScope:
    """Evaluate one channel instance's active grants without IO."""

    @classmethod
    def evaluate(
        cls,
        *,
        chat_id: str,
        grants: Sequence[ChatGrant],
        allowlist_enabled: bool | None = None,
    ) -> bool:
        denied = any(
            grant.chat_id == chat_id and grant.effect is GrantEffect.DENY for grant in grants
        )
        if denied:
            return False

        if any(grant.chat_id == chat_id for grant in grants):
            return True

        has_allow_list = any(grant.effect is GrantEffect.ALLOW for grant in grants)
        restricted = has_allow_list if allowlist_enabled is None else allowlist_enabled
        return not restricted
