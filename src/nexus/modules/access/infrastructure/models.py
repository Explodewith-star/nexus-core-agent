"""Access-control persistence models."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from nexus.shared.infra.db import Base


class AccessRoleRow(Base):
    __tablename__ = "access_roles"

    role_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_instance_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    identity_id: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    granted_by: Mapped[str | None] = mapped_column(Text)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("role IN ('creator', 'operator')", name="ck_access_roles_role"),
        CheckConstraint("source IN ('bootstrap', 'command', 'cli')", name="ck_access_roles_source"),
        Index(
            "uq_access_roles_active",
            "tenant_id",
            "channel_instance_id",
            "channel_user_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index(
            "ix_access_roles_subject",
            "tenant_id",
            "channel_instance_id",
            "channel_user_id",
            "revoked_at",
        ),
    )


class ChatGrantRow(Base):
    __tablename__ = "chat_grants"

    grant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_instance_id: Mapped[str] = mapped_column(Text, nullable=False)
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    effect: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("kind IN ('direct', 'group')", name="ck_chat_grants_kind"),
        CheckConstraint("effect IN ('allow', 'deny')", name="ck_chat_grants_effect"),
        CheckConstraint("source IN ('seed_env', 'command', 'cli')", name="ck_chat_grants_source"),
        Index(
            "uq_chat_grants_active",
            "tenant_id",
            "channel_instance_id",
            "chat_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index(
            "ix_chat_grants_policy",
            "tenant_id",
            "channel_instance_id",
            "effect",
            "revoked_at",
        ),
    )


class AdminCommandRow(Base):
    __tablename__ = "admin_commands"

    command_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_instance_id: Mapped[str] = mapped_column(Text, nullable=False)
    actor_type: Mapped[str] = mapped_column(Text, nullable=False)
    actor_identity_id: Mapped[str] = mapped_column(Text, nullable=False)
    actor_channel_user_id: Mapped[str | None] = mapped_column(Text)
    conversation_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_message_id: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target_chat_id: Mapped[str | None] = mapped_column(Text)
    target_kind: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    resolution: Mapped[str | None] = mapped_column(Text)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by_message_id: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint(
            "actor_type IN ('channel_user', 'console_user')", name="ck_admin_commands_actor_type"
        ),
        CheckConstraint(
            "status IN ('proposed', 'awaiting', 'executed', 'cancelled', 'expired', 'failed')",
            name="ck_admin_commands_status",
        ),
        CheckConstraint(
            "action IN ('allow_add', 'allow_remove', 'deny_add', 'deny_remove', "
            "'scope_list', 'help', 'operator_add', 'operator_remove', 'undo', "
            "'policy_export', 'policy_import')",
            name="ck_admin_commands_action",
        ),
        CheckConstraint(
            "target_kind IS NULL OR target_kind IN ('direct', 'group')",
            name="ck_admin_commands_target_kind",
        ),
        CheckConstraint("expires_at > requested_at", name="ck_admin_commands_expiry"),
        UniqueConstraint(
            "tenant_id",
            "channel_instance_id",
            "source_message_id",
            name="uq_admin_commands_source",
        ),
        Index(
            "ix_admin_commands_actor",
            "tenant_id",
            "channel_instance_id",
            "actor_channel_user_id",
            "status",
            "expires_at",
        ),
        Index(
            "uq_admin_commands_pending_actor",
            "tenant_id",
            "channel_instance_id",
            "actor_channel_user_id",
            "conversation_id",
            unique=True,
            postgresql_where=text("status = 'awaiting' AND actor_channel_user_id IS NOT NULL"),
        ),
        Index(
            "uq_admin_commands_confirmation_message",
            "tenant_id",
            "channel_instance_id",
            "actor_channel_user_id",
            "conversation_id",
            "resolved_by_message_id",
            unique=True,
            postgresql_where=text("resolved_by_message_id IS NOT NULL"),
        ),
    )


class AccessPolicyStateRow(Base):
    """Persists one-time legacy import state and policy ETag version."""

    __tablename__ = "access_policy_state"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    channel_instance_id: Mapped[str] = mapped_column(Text, primary_key=True)
    bootstrap_complete: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    allowlist_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    admin_blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


__all__ = [
    "AccessPolicyStateRow",
    "AccessRoleRow",
    "AdminCommandRow",
    "ChatGrantRow",
]
