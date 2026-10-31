"""心智状态：心情、关系、内心独白、反思

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-02

四张新表，全部与 ``fact_records`` 物理隔离：

* ``agent_moods``：全局心情（单行）。存 `valence/arousal/patience` + **演化到哪一刻**。
  ``updated_at`` 不是审计字段而是**状态的一部分**——衰减要按"距上次多久"算，
  用 ``created_at`` 会让每次加载都从创建时间开始衰减，第一次之后就永远贴着基线。
* ``relationship_states``：按人（``channel_user_id``）的印象，跨会话共享。
* ``agent_thoughts``：内心独白 + 这一轮的自评。**永不进 outbox**。
* ``agent_reflections``：她自己琢磨出来的判断。注入时标注"这是你的猜测"，
  不进证据池。

表里全部带 CHECK 约束，而不只靠 Python 侧校验：这些值是**模型驱动**的，
一旦有写错的路径（新代码、手工 SQL、将来别的写入方），越界值会在
下一轮被原样注入 prompt，症状是"她突然莫名其妙地极度亢奋/极度低落"，
从数据里根本看不出来是脏值。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_moods",
        sa.Column("agent_id", sa.Text(), primary_key=True),
        sa.Column("valence", sa.Float(), nullable=False),
        sa.Column("arousal", sa.Float(), nullable=False),
        sa.Column("patience", sa.Float(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("valence >= -1 AND valence <= 1", name="ck_agent_moods_valence"),
        sa.CheckConstraint("arousal >= 0 AND arousal <= 1", name="ck_agent_moods_arousal"),
        sa.CheckConstraint("patience >= 0 AND patience <= 1", name="ck_agent_moods_patience"),
    )

    op.create_table(
        "relationship_states",
        sa.Column("agent_id", sa.Text(), primary_key=True),
        sa.Column("channel_user_id", sa.Text(), primary_key=True),
        sa.Column("familiarity", sa.Float(), nullable=False, server_default=sa.text("0")),
        sa.Column("warmth", sa.Float(), nullable=False, server_default=sa.text("0")),
        sa.Column("interaction_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_interaction_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "familiarity >= 0 AND familiarity <= 1", name="ck_relationship_familiarity"
        ),
        sa.CheckConstraint("warmth >= -1 AND warmth <= 1", name="ck_relationship_warmth"),
        sa.CheckConstraint("interaction_count >= 0", name="ck_relationship_count_nonneg"),
    )

    op.create_table(
        "agent_thoughts",
        sa.Column("thought_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("conversation_id", sa.Text(), nullable=False),
        sa.Column("message_id", sa.Text(), nullable=True),
        sa.Column("thought", sa.Text(), nullable=False),
        sa.Column("appraisal", sa.Text(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_agent_thoughts_conversation_time",
        "agent_thoughts",
        ["conversation_id", "occurred_at"],
    )

    op.create_table(
        "agent_reflections",
        sa.Column("reflection_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("agent_id", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("subject_id", sa.Text(), nullable=False),
        sa.Column("conversation_id", sa.Text(), nullable=True),
        sa.Column("insight", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False, server_default=sa.text("0.5")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "confidence >= 0 AND confidence <= 1", name="ck_agent_reflections_confidence"
        ),
    )
    op.create_index(
        "ix_agent_reflections_subject",
        "agent_reflections",
        ["agent_id", "subject_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_agent_reflections_subject", table_name="agent_reflections")
    op.drop_table("agent_reflections")
    op.drop_index("ix_agent_thoughts_conversation_time", table_name="agent_thoughts")
    op.drop_table("agent_thoughts")
    op.drop_table("relationship_states")
    op.drop_table("agent_moods")
