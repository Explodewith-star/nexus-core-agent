"""Persist member learning choices in their originating group."""

import sqlalchemy as sa
from alembic import op

revision = "e17c0042d313"
down_revision = "e17c0042d312"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "group_memory_learning_choices",
        sa.Column("message_id", sa.Text(), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.Text(),
            sa.ForeignKey("conversations.conversation_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("channel_user_id", sa.Text(), nullable=False),
        sa.Column("allowed", sa.Boolean(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("channel_sequence", sa.BigInteger()),
    )
    op.create_index(
        "ix_group_memory_learning_choices_sender",
        "group_memory_learning_choices",
        ["conversation_id", "channel_user_id", "occurred_at", "channel_sequence", "message_id"],
    )


def downgrade() -> None:
    op.drop_table("group_memory_learning_choices")
