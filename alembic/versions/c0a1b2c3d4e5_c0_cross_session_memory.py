"""c0 cross session memory foundation

C0（跨会话记忆联动 C1–C4 的基建）：

* ``conversations.display_name`` —— 人看得懂的名字，否则"在哪里认识的"渲染不出来；
* ``person_encounters`` —— 接触时间线，C1「最近认识谁」的唯一事实来源；
* ``ix_messages_sender_time`` —— 按人跨会话取他说过的话，否则是全表扫；
* ``persons`` 1:1 回填 —— 结构先立起来，跨渠道合并另行处理（宁可拆不要错并）。

Revision ID: c0a1b2c3d4e5
Revises: 5e21a18b5ab8
Create Date: 2026-11-16 21:40:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c0a1b2c3d4e5"
down_revision = "5e21a18b5ab8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("conversations", sa.Column("display_name", sa.Text(), nullable=True))

    op.create_table(
        "person_encounters",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("channel_instance_id", sa.Text(), nullable=False),
        sa.Column("subject_channel_user_id", sa.Text(), nullable=False),
        sa.Column("conversation_id", sa.Text(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("message_count", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("first_message_id", sa.Text(), nullable=False),
        sa.Column("first_quote", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("intro_kind", sa.Text(), server_default=sa.text("'appeared'"), nullable=False),
        sa.CheckConstraint("message_count > 0", name="ck_encounter_count_positive"),
        sa.CheckConstraint("first_seen_at <= last_seen_at", name="ck_encounter_clock_order"),
        sa.CheckConstraint(
            "intro_kind IN ('self_intro', 'introduced_by', 'appeared')",
            name="ck_encounter_intro_kind",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["conversations.conversation_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id",
            "channel_instance_id",
            "subject_channel_user_id",
            "conversation_id",
        ),
    )
    op.create_index("ix_encounters_recent", "person_encounters", ["tenant_id", "first_seen_at"])
    op.create_index(
        "ix_encounters_person",
        "person_encounters",
        ["tenant_id", "channel_instance_id", "subject_channel_user_id"],
    )

    op.create_index(
        "ix_messages_sender_time", "messages", ["sender_channel_user_id", "occurred_at"]
    )

    # persons 1:1 回填：一个渠道身份一个人。跨渠道合并只走 aliases + 人工确认，
    # 合并错了是不可逆的（把 A 的私事算到 B 头上），所以不在这里猜。
    op.execute(
        """
        INSERT INTO persons (person_id, tenant_id, display_name)
        SELECT 'p-' || ci.identity_id, ci.tenant_id, ci.display_name
        FROM channel_identities AS ci
        WHERE ci.person_id IS NULL
        ON CONFLICT (person_id) DO NOTHING
        """
    )
    op.execute(
        """
        UPDATE channel_identities AS ci
        SET person_id = 'p-' || ci.identity_id
        FROM persons AS p
        WHERE ci.person_id IS NULL AND p.person_id = 'p-' || ci.identity_id
        """
    )


def downgrade() -> None:
    op.execute("UPDATE channel_identities SET person_id = NULL")
    op.execute("DELETE FROM persons")
    op.drop_index("ix_messages_sender_time", table_name="messages")
    op.drop_index("ix_encounters_person", table_name="person_encounters")
    op.drop_index("ix_encounters_recent", table_name="person_encounters")
    op.drop_table("person_encounters")
    op.drop_column("conversations", "display_name")
