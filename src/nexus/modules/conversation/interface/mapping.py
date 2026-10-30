"""契约 → 领域命令的映射。

这是分层的关键接缝：pydantic 模型只出现在接口层，领域层不认识它们。
"""

from __future__ import annotations

from typing import Any

from nexus.contracts.canonical_event import CanonicalEvent
from nexus.modules.conversation.application.ports import InboundEventRecord
from nexus.modules.conversation.application.receive_event import ReceiveEventCommand
from nexus.modules.conversation.domain.value_objects import (
    ConversationKind,
    ConversationScope,
    IncomingMessage,
)


def to_command(event: CanonicalEvent) -> ReceiveEventCommand:
    scope = ConversationScope(
        tenant_id=event.scope.tenant_id,
        workspace_id=event.scope.workspace_id,
        channel_type=event.channel.channel_type.value,
        channel_instance_id=event.channel.channel_instance_id,
    )

    record = InboundEventRecord(
        event_id=event.event_id,
        tenant_id=scope.tenant_id,
        workspace_id=scope.workspace_id,
        channel_type=scope.channel_type,
        channel_instance_id=scope.channel_instance_id,
        conversation_id=event.conversation.conversation_id,
        message_id=event.message.message_id,
        event_type=event.event_type.value,
        occurred_at=event.occurred_at,
        idempotency_key=event.idempotency_key,
        payload=event.model_dump(mode="json"),
    )

    message: IncomingMessage | None = None
    if event.event_type.value == "message.created":
        message = IncomingMessage(
            message_id=event.message.message_id,
            sender_channel_user_id=event.sender.channel_user_id,
            occurred_at=event.occurred_at,
            channel_sequence=event.message.channel_sequence,
        )

    return ReceiveEventCommand(
        record=record,
        scope=scope,
        conversation_kind=ConversationKind(event.conversation.kind.value),
        conversation_title=event.conversation.title,
        message=message,
        content=_content(event),
    )


def _content(event: CanonicalEvent) -> dict[str, Any]:
    return {
        "parts": [part.model_dump(mode="json") for part in event.content_parts],
        "mentions": [mention.model_dump(mode="json") for mention in (event.mentions or [])],
    }
