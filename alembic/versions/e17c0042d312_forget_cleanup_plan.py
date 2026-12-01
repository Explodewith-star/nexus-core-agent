"""Persist target and source coordinates for interrupted forget requests."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "e17c0042d312"
down_revision = "e17c0042d311"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("forget_requests", sa.Column("fact_cleanup_plan", JSONB()))
    op.add_column("forget_requests", sa.Column("target_cleanup_plan", JSONB()))


def downgrade() -> None:
    op.drop_column("forget_requests", "target_cleanup_plan")
    op.drop_column("forget_requests", "fact_cleanup_plan")
