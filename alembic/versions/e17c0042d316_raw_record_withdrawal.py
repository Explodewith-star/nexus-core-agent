"""Allow conservative raw recall suppression after withdrawing a single record."""

from alembic import op

revision = "e17c0042d316"
down_revision = "e17c0042d315"
branch_labels = None
depends_on = None

_TABLE = "episode_source_blocks"
_CONSTRAINT = "ck_episode_block_reason"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(
        _CONSTRAINT,
        _TABLE,
        "reason_code IN ('private', 'expired', 'forgotten', 'record_withdrawn')",
    )


def downgrade() -> None:
    op.execute(
        "UPDATE episode_source_blocks SET reason_code = 'forgotten' "
        "WHERE reason_code = 'record_withdrawn'"
    )
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(
        _CONSTRAINT, _TABLE, "reason_code IN ('private', 'expired', 'forgotten')"
    )
