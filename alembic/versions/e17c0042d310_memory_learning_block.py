"""Persist the long-term memory decision for incoming messages."""

import sqlalchemy as sa
from alembic import op

revision = "e17c0042d310"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column(
            "memory_learning_blocked", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_column("messages", "memory_learning_blocked")
