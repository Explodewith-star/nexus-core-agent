"""person summaries projection

2026-11-25：把「按人聚合的熟人册」从**现算**改成**可重建投影**。

背景：``person_encounters`` 的主键含 ``conversation_id``（同一个人跨会话多行，
实测 26 行里一个 wxid 占 5 行）。把它直接当人级表读，会出现"活跃的人占满名额"
和"老熟人排不进前 N"——后者在真机上的表现是"问她都认识谁，她说茶云和羊驼
没印象"，而 20 分钟前她刚说过认识茶云。

``person_summaries`` 只存**可由 person_encounters 重算**的聚合：
第一次见的会话/时间/原话、最后一次见、累计条数。称呼与画像不在这里
（它们各有自己的表，按需 join）。

为什么值得多一张表：
1. 读路径不再随会话数增长（一个 20 人群的好友会让事件表行数 ≈ 人数 × 群数）；
2. 排序键 ``last_seen_at`` 有独立索引，"最近打交道的人"是一次索引扫描；
3. **可重建**——``scripts/rebuild_person_summaries.py --check`` 能对比漂移，
   于是"名单不对"从"她不认识人"降级成一个可以修的数据问题。

Revision ID: b2c3d4e5f6a7
Revises: a7b8c9d0e1f2
Create Date: 2026-11-25 21:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b2c3d4e5f6a7"
down_revision = "a7b8c9d0e1f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "person_summaries",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("channel_instance_id", sa.Text(), nullable=False),
        sa.Column("subject_channel_user_id", sa.Text(), nullable=False),
        sa.Column("first_conversation_id", sa.Text(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("message_count", sa.Integer(), nullable=False),
        sa.Column("first_message_id", sa.Text(), nullable=False),
        sa.Column("first_quote", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("intro_kind", sa.Text(), server_default=sa.text("'appeared'"), nullable=False),
        sa.Column("rebuilt_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("message_count > 0", name="ck_person_summary_count"),
        sa.CheckConstraint("last_seen_at >= first_seen_at", name="ck_person_summary_clock"),
        sa.PrimaryKeyConstraint(
            "tenant_id",
            "channel_instance_id",
            "subject_channel_user_id",
            name="person_summaries_pkey",
        ),
    )
    # 熟人册的主查询：按"最近打交道"取前 N 个人。
    op.create_index(
        "ix_person_summaries_recent",
        "person_summaries",
        ["tenant_id", "channel_instance_id", "last_seen_at"],
    )
    # 建表时立刻用事件表回填一次：投影为空会让熟人册在迁移后瞬间变空，
    # 而"她不认识人了"是最难被接受的一种退化。
    op.execute(
        """
        INSERT INTO person_summaries (
            tenant_id, channel_instance_id, subject_channel_user_id,
            first_conversation_id, first_seen_at, last_seen_at, message_count,
            first_message_id, first_quote, intro_kind, rebuilt_at
        )
        SELECT DISTINCT ON (tenant_id, channel_instance_id, subject_channel_user_id)
            tenant_id, channel_instance_id, subject_channel_user_id,
            conversation_id, first_seen_at, last_seen_at, message_count,
            first_message_id, first_quote, intro_kind, now()
        FROM (
            SELECT
                tenant_id, channel_instance_id, subject_channel_user_id,
                conversation_id, first_seen_at, first_message_id, first_quote, intro_kind,
                max(last_seen_at) OVER person AS last_seen_at,
                sum(message_count) OVER person AS message_count
            FROM person_encounters
            WINDOW person AS (PARTITION BY tenant_id, channel_instance_id, subject_channel_user_id)
        ) AS aggregated
        ORDER BY tenant_id, channel_instance_id, subject_channel_user_id, first_seen_at ASC
        """
    )


def downgrade() -> None:
    op.drop_index("ix_person_summaries_recent", table_name="person_summaries")
    op.drop_table("person_summaries")
