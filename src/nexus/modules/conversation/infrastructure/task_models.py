"""Persistent task lanes and leased work; registered alongside the existing ORM."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from nexus.shared.infra.db import Base


class TaskLaneRow(Base):
    __tablename__ = "conversation_task_lanes"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.conversation_id", ondelete="CASCADE"), primary_key=True
    )
    pool: Mapped[str] = mapped_column(Text, primary_key=True)
    last_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (CheckConstraint("pool IN ('chat', 'enhancement')", name="ck_task_lane_pool"),)


class ConversationTaskRow(Base):
    __tablename__ = "conversation_tasks"

    task_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.conversation_id", ondelete="CASCADE"), nullable=False
    )
    source_message_id: Mapped[str] = mapped_column(
        Text, ForeignKey("messages.message_id", ondelete="CASCADE"), nullable=False
    )
    task_kind: Mapped[str] = mapped_column(Text, nullable=False)
    pool: Mapped[str] = mapped_column(Text, nullable=False)
    input_version: Mapped[int] = mapped_column(Integer, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    channel_sequence: Mapped[int | None] = mapped_column(BigInteger)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(Text)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text)
    terminal_reason: Mapped[str | None] = mapped_column(Text)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: 自动重排过的时间。**只允许自动恢复一次**：再失败就不再用它阻塞会话
    #: （观察丢失，但不会把整个群冻住）。见迁移 ``a7b8c9d0e1f2``。
    auto_recovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index(
            "uq_conversation_task_source",
            "tenant_id",
            "source_message_id",
            "task_kind",
            unique=True,
            postgresql_where=text("pool = 'chat'"),
        ),
        Index(
            "uq_enhancement_task_source",
            "tenant_id",
            "source_message_id",
            "task_kind",
            "input_version",
            unique=True,
            postgresql_where=text("pool = 'enhancement'"),
        ),
        CheckConstraint("pool IN ('chat', 'enhancement')", name="ck_conversation_task_pool"),
        CheckConstraint(
            "state IN ('pending','leased','retry_wait','completed','failed','cancelled','expired')",
            name="ck_conversation_task_state",
        ),
        CheckConstraint(
            "attempt >= 0 AND max_attempts > 0 AND attempt <= max_attempts",
            name="ck_conversation_task_attempt",
        ),
        CheckConstraint("input_version >= 0", name="ck_conversation_task_version"),
        CheckConstraint("deadline_at > available_at", name="ck_conversation_task_deadline"),
        CheckConstraint(
            "(state = 'leased' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) OR "
            "(state <> 'leased' AND lease_token IS NULL AND lease_until IS NULL)",
            name="ck_conversation_task_lease",
        ),
        CheckConstraint(
            "(state IN ('completed','failed','cancelled','expired') AND "
            "finished_at IS NOT NULL AND terminal_reason IS NOT NULL) OR "
            "(state IN ('pending','leased','retry_wait') AND "
            "finished_at IS NULL AND terminal_reason IS NULL)",
            name="ck_conversation_task_terminal",
        ),
        Index(
            "ix_conversation_tasks_pending",
            "tenant_id",
            "conversation_id",
            "pool",
            "occurred_at",
            "channel_sequence",
            "source_message_id",
            postgresql_where=text("state IN ('pending','leased','retry_wait')"),
        ),
    )
