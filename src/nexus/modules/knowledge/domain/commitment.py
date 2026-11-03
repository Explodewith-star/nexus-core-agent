"""Conversation-scoped, explicitly confirmed commitments."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError


class CommitmentStatus(StrEnum):
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    OPEN = "open"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, kw_only=True)
class Commitment(ValueObject):
    commitment_id: str
    tenant_id: str
    workspace_id: str | None
    conversation_id: str
    created_by_identity_id: str
    created_by_channel_user_id: str
    debtor_channel_user_id: str | None
    debtor_label: str
    creditor_channel_user_id: str | None
    creditor_label: str
    obligation: str
    source_message_id: str
    source_quote: str
    status: CommitmentStatus
    requested_at: datetime
    confirmed_at: datetime | None = None
    completed_at: datetime | None = None
    completion_message_id: str | None = None
    completion_quote: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "commitment_id",
            "tenant_id",
            "conversation_id",
            "created_by_identity_id",
            "created_by_channel_user_id",
            "debtor_label",
            "creditor_label",
            "obligation",
            "source_message_id",
            "source_quote",
        ):
            if not getattr(self, name):
                raise InvalidValueError(f"{name} 不能为空")
        if self.status in {CommitmentStatus.OPEN, CommitmentStatus.COMPLETED} and (
            self.confirmed_at is None
        ):
            raise InvalidValueError("已确认的承诺必须有 confirmed_at")
        if self.status is CommitmentStatus.COMPLETED and (
            self.completed_at is None or not self.completion_message_id or not self.completion_quote
        ):
            raise InvalidValueError("已完成的承诺必须保留完成来源")
