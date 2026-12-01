"""Persist a teaching intent until the same speaker supplies its body."""

import sqlalchemy as sa
from alembic import op

revision = "e17c0042d311"
down_revision = "e17c0042d310"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_knowledge", sa.Column("instruction_message_id", sa.Text()))
    op.create_table(
        "agent_teaching_pending",
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("channel_instance_id", sa.Text(), primary_key=True),
        sa.Column("agent_id", sa.Text(), primary_key=True),
        sa.Column("conversation_id", sa.Text(), primary_key=True),
        sa.Column("taught_by", sa.Text(), primary_key=True),
        sa.Column("message_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("agent_teaching_pending")
    op.drop_column("agent_knowledge", "instruction_message_id")
