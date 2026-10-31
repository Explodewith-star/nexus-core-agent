"""心智第二阶段：态度、习惯化、拍一拍流水

Revision ID: 0006
Revises: 0005
Create Date: 2026-10-31

三处改动，全部来自 2026-10-31 真机连测暴露的问题：

1. ``agent_moods`` 加习惯化三列（``last_appraisal`` / ``appraisal_streak`` /
   ``appraisal_at``）。心情从"增量累加"改成"指数移动平均 + 习惯化"，
   必须记住"上一个评价是什么、连着出现几次"，否则每次从 0 开始，
   "第 4 次起反应变淡"永远不会发生——而线性累加正是心情被打到 -1.0 的原因。
2. ``relationship_states`` 加 ``attitude`` 与 ``stonewalled_until``。
   前者是"这会儿对他什么态度"（12h 半衰期），与 ``warmth``（长期感情，7d）
   分开；后者是极端言行触发的一段时间不理他，**必须有到期**。
3. 新表 ``nudge_log``：拍一拍的额度与流水。放内存的话通道重启就归零。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_moods", sa.Column("last_appraisal", sa.Text(), nullable=True))
    op.add_column(
        "agent_moods",
        sa.Column("appraisal_streak", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "agent_moods", sa.Column("appraisal_at", sa.DateTime(timezone=True), nullable=True)
    )

    op.add_column(
        "relationship_states",
        sa.Column("attitude", sa.Float(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "relationship_states",
        sa.Column("stonewalled_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_relationship_attitude",
        "relationship_states",
        "attitude >= -1 AND attitude <= 1",
    )

    op.create_table(
        "nudge_log",
        sa.Column("nudge_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("agent_id", sa.Text(), nullable=False),
        sa.Column("channel_user_id", sa.Text(), nullable=False),
        sa.Column("conversation_id", sa.Text(), nullable=False),
        sa.Column("responded", sa.Boolean(), nullable=False),
        sa.Column("declined", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_nudge_log_user_time", "nudge_log", ["agent_id", "channel_user_id", "occurred_at"]
    )
    op.create_index("ix_nudge_log_time", "nudge_log", ["agent_id", "occurred_at"])


def downgrade() -> None:
    op.drop_index("ix_nudge_log_time", table_name="nudge_log")
    op.drop_index("ix_nudge_log_user_time", table_name="nudge_log")
    op.drop_table("nudge_log")

    op.drop_constraint("ck_relationship_attitude", "relationship_states", type_="check")
    op.drop_column("relationship_states", "stonewalled_until")
    op.drop_column("relationship_states", "attitude")

    op.drop_column("agent_moods", "appraisal_at")
    op.drop_column("agent_moods", "appraisal_streak")
    op.drop_column("agent_moods", "last_appraisal")
