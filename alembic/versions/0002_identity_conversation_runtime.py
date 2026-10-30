"""identity 基础表 + conversation 运行时表

Revision ID: 0002
Revises: 0001_init
Create Date: 2026-10-30

identity 必须先于 knowledge（fact_records 外键依赖 channel_identities）。

Revision ID: 0002
Revises: 0001_init
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001_init"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "persons",
        sa.Column("person_id", sa.Text(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column(
            "merged_into",
            sa.Text(),
            sa.ForeignKey("persons.person_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.create_index("ix_persons_tenant_active", "persons", ["tenant_id", "person_id"])

    op.create_table(
        "channel_identities",
        sa.Column("identity_id", sa.Text(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column(
            "person_id",
            sa.Text(),
            sa.ForeignKey("persons.person_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("channel_type", sa.Text(), nullable=False),
        sa.Column("channel_instance_id", sa.Text(), nullable=False),
        sa.Column("channel_user_id", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "tenant_id",
            "channel_instance_id",
            "channel_user_id",
            name="uq_channel_identities_external",
        ),
    )
    op.create_index("ix_channel_identities_person", "channel_identities", ["person_id"])

    op.create_table(
        "identity_aliases",
        sa.Column("alias_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "identity_id",
            sa.Text(),
            sa.ForeignKey("channel_identities.identity_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("alias", sa.Text(), nullable=False),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_identity_aliases_lookup", "identity_aliases", ["identity_id", "valid_from"])

    op.create_table(
        "autonomy_budgets",
        sa.Column(
            "conversation_id",
            sa.Text(),
            sa.ForeignKey("conversations.conversation_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("energy", sa.Integer(), nullable=False),
        sa.Column("last_refill_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("max_energy", sa.Integer(), nullable=False),
        sa.Column("regen_per_minute", sa.Integer(), nullable=False),
        sa.Column("busy_threshold", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.CheckConstraint("energy >= 0 AND energy <= max_energy", name="ck_autonomy_energy_range"),
        sa.CheckConstraint("regen_per_minute >= 0", name="ck_autonomy_regen_nonneg"),
        sa.CheckConstraint("busy_threshold >= 0", name="ck_autonomy_threshold_nonneg"),
    )

    op.create_table(
        "chat_actions",
        sa.Column("action_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("conversation_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("target_message_id", sa.Text(), nullable=True),
        sa.Column("reason_code", sa.Text(), nullable=True),
        sa.Column("cost_micro_usd", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("cost_micro_usd >= 0", name="ck_chat_actions_cost_nonneg"),
    )
    op.create_index(
        "ix_chat_actions_conversation_time", "chat_actions", ["conversation_id", "occurred_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_chat_actions_conversation_time", table_name="chat_actions")
    op.drop_table("chat_actions")
    op.drop_table("autonomy_budgets")
    op.drop_index("ix_identity_aliases_lookup", table_name="identity_aliases")
    op.drop_table("identity_aliases")
    op.drop_index("ix_channel_identities_person", table_name="channel_identities")
    op.drop_table("channel_identities")
    op.drop_index("ix_persons_tenant_active", table_name="persons")
    op.drop_table("persons")
