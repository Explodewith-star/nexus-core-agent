"""契约 → 领域命令的映射。

这是分层的关键接缝：pydantic 模型只出现在接口层，领域层不认识它们。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from nexus.contracts.canonical_event import CanonicalEvent
from nexus.modules.conversation.application.ports import InboundEventRecord
from nexus.modules.conversation.application.produce_response import ProduceResponseCommand
from nexus.modules.conversation.application.prompt import (
    DEFAULT_PERSONA,
    DEFAULT_RULES,
    StableBlocks,
)
from nexus.modules.conversation.application.receive_event import ReceiveEventCommand
from nexus.modules.conversation.domain.output_policy import Claim
from nexus.modules.conversation.domain.participation import ParticipationSignal
from nexus.modules.conversation.domain.value_objects import (
    ConversationKind,
    ConversationScope,
    IncomingMessage,
)
from nexus.modules.conversation.interface.schemas import ReplyRequestBody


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
        # 渠道给的名字要一路带到应用层：落库即学称呼靠它，
        # 群里渲染「谁在说话」也靠它（以前它在这一层就被丢掉了）。
        sender_display_name=event.sender.display_name,
    )


def _content(event: CanonicalEvent) -> dict[str, Any]:
    return {
        "parts": [part.model_dump(mode="json") for part in event.content_parts],
        "mentions": [mention.model_dump(mode="json") for mention in (event.mentions or [])],
    }


# ------------------------------------------------------------ 回复请求的映射


def to_reply_command(body: ReplyRequestBody, *, now: datetime) -> ProduceResponseCommand:
    """HTTP 请求体 → 应用层命令。

    ``occurred_at`` 缺省时用服务器当前时间：调试接口不该逼迫调用方
    构造时间戳，但一旦提供就必须尊重（回放测试依赖它）。
    """
    occurred_at = body.occurred_at or now
    return ProduceResponseCommand(
        tenant_id=body.tenant_id,
        workspace_id=body.workspace_id,
        conversation_id=body.conversation_id,
        channel_type=body.channel_type,
        channel_instance_id=body.channel_instance_id,
        message=IncomingMessage(
            message_id=body.message_id,
            sender_channel_user_id=body.sender_channel_user_id,
            occurred_at=occurred_at,
        ),
        signal=ParticipationSignal(
            message_id=body.message_id,
            occurred_at=occurred_at,
            text=body.text,
            mentioned=body.signal.mentioned,
            is_direct_message=body.signal.is_direct_message,
            replies_to_agent=body.signal.replies_to_agent,
            interest_score=body.signal.interest_score,
        ),
        stable=StableBlocks(
            rules=body.rules or DEFAULT_RULES,
            persona=body.persona or DEFAULT_PERSONA,
        ),
        scope=body.disclosure_scope,
        sensitivity=body.sensitivity,
        claims=tuple(
            Claim(
                claim_id=claim.claim_id,
                text=claim.text,
                verification=claim.verification,
                evidence_refs=tuple(claim.evidence_refs),
            )
            for claim in body.claims
        ),
        memory=body.memory,
        recent_messages=body.recent_messages,
        max_chars=body.max_chars,
        # 调试入口也带上"谁在说"：不带的话 `/internal/replies` 永远建不出关系状态，
        # 用它做手工验证的人会以为关系层没工作。生产路径由 worker 显式传批尾发送者。
        channel_user_id=body.sender_channel_user_id,
    )
