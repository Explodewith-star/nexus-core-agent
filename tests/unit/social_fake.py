from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from nexus.modules.conversation.application.social import SocialContext
from nexus.modules.conversation.domain.mind import Relationship
from nexus.modules.conversation.domain.social import SocialScope


class FakeSocial:
    def __init__(self) -> None:
        self.loaded: list[SocialScope] = []
        self.queued: list[tuple[str, tuple[str, ...]]] = []
        self.confirmed: list[str] = []
        self.relationship = Relationship()

    async def context(
        self, scope: SocialScope, *, message_ids: Sequence[str], at: datetime
    ) -> SocialContext:
        self.loaded.append(scope)
        return SocialContext(relationship=self.relationship, text="社交资料：对方允许叫阿林。")

    async def queue(
        self,
        scope: SocialScope,
        *,
        response_id: str,
        source_message_id: str,
        parts: Sequence[str],
        appraisal: str,
        queued_at: datetime,
    ) -> None:
        self.queued.append((response_id, tuple(parts)))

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
    ) -> None:
        self.confirmed.append(message_id)
