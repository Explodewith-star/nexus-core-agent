"""Keep separate pending teaching instructions for the same speaker."""

from alembic import op

revision = "e17c0042d315"
down_revision = "e17c0042d314"
branch_labels = None
depends_on = None

_SCOPE = ["tenant_id", "channel_instance_id", "agent_id", "conversation_id", "taught_by"]
_TABLE = "agent_teaching_pending"
_PRIMARY_KEY = "agent_teaching_pending_pkey"


def upgrade() -> None:
    op.drop_constraint(_PRIMARY_KEY, _TABLE, type_="primary")
    op.create_primary_key(_PRIMARY_KEY, _TABLE, [*_SCOPE, "message_id"])


def downgrade() -> None:
    op.execute(
        "DELETE FROM agent_teaching_pending AS older USING agent_teaching_pending AS newer "
        "WHERE (older.tenant_id, older.channel_instance_id, older.agent_id, "
        "older.conversation_id, older.taught_by) = "
        "(newer.tenant_id, newer.channel_instance_id, newer.agent_id, "
        "newer.conversation_id, newer.taught_by) "
        "AND (older.opened_at, older.message_id) < (newer.opened_at, newer.message_id)"
    )
    op.drop_constraint(_PRIMARY_KEY, _TABLE, type_="primary")
    op.create_primary_key(_PRIMARY_KEY, _TABLE, _SCOPE)
