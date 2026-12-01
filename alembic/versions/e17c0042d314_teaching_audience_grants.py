"""Bind explicit teaching grants to an immutable knowledge version."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "e17c0042d314"
down_revision = "e17c0042d313"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_knowledge",
        sa.Column(
            "audience_grants", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
    )


def downgrade() -> None:
    op.drop_column("agent_knowledge", "audience_grants")
