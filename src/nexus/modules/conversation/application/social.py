"""Social ports use the same transaction as messages, decisions and outbox."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from nexus.modules.conversation.domain.mind import Reflection, Relationship
from nexus.modules.conversation.domain.social import SocialScope


@dataclass(frozen=True, kw_only=True)
class SocialContext:
    relationship: Relationship
    text: str = ""
    evidence_ref: str = ""
    evidence_text: str = ""
    reflections: tuple[Reflection, ...] = ()


class SocialRepository(Protocol):
    async def context(
        self,
        scope: SocialScope,
        *,
        message_ids: Sequence[str],
        at: datetime,
        require_reflection_sources: bool = False,
    ) -> SocialContext: ...

    async def has_reply(self, scope: SocialScope, *, source_message_id: str) -> bool: ...

    async def queue(
        self,
        scope: SocialScope,
        *,
        response_id: str,
        source_message_id: str,
        source_message_ids: Sequence[str] = (),
        parts: Sequence[str],
        appraisal: str,
        queued_at: datetime,
        track_relationship: bool = True,
        track_question_obligation: bool = False,
    ) -> None: ...

    async def confirm(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        agent_id: str,
        conversation_id: str,
        message_id: str,
        occurred_at: datetime,
        content: Mapping[str, Any],
    ) -> None: ...
