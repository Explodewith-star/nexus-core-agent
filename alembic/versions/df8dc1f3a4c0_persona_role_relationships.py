"""Persist account-bound persona relationships and private consent."""

import sqlalchemy as sa
from alembic import op

revision = "df8dc1f3a4c0"
down_revision = "e17c0042d316"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "persona_role_bindings",
        sa.Column("binding_id", sa.Text(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("channel_instance_id", sa.Text(), nullable=False),
        sa.Column("channel_type", sa.Text(), nullable=False),
        sa.Column("agent_id", sa.Text(), nullable=False),
        sa.Column("subject_id", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("variant", sa.Text(), nullable=False),
        sa.Column("bound_by", sa.Text(), nullable=False),
        sa.Column("bound_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "channel_type = 'wechat_desktop' AND agent_id <> subject_id",
            name="ck_persona_role_binding_scope",
        ),
        sa.CheckConstraint(
            "(role = 'mother' AND variant = 'unspecified') OR "
            "(role = 'older_brother' AND variant IN ('unspecified', 'family', 'online'))",
            name="ck_persona_role_binding_type",
        ),
    )
    op.create_index(
        "uq_persona_role_active_subject",
        "persona_role_bindings",
        ["tenant_id", "channel_instance_id", "agent_id", "subject_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index(
        "uq_persona_role_active_mother",
        "persona_role_bindings",
        ["tenant_id", "channel_instance_id", "agent_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL AND role = 'mother'"),
    )
    op.create_table(
        "persona_role_grants",
        sa.Column("grant_id", sa.Text(), primary_key=True),
        sa.Column(
            "binding_id",
            sa.Text(),
            sa.ForeignKey("persona_role_bindings.binding_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("conversation_id", sa.Text(), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False, unique=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "uq_persona_role_active_grant",
        "persona_role_grants",
        ["binding_id", "conversation_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.add_column(
        "social_deliveries",
        sa.Column("role_context_used", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("social_deliveries", "role_context_used")
    op.drop_table("persona_role_grants")
    op.drop_table("persona_role_bindings")
