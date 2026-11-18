"""d1 agent knowledge

D1（记忆共通）的第一张表：**她自己学到的东西**。

`fact_records` 是「某个人是什么样」的画像（`(subject, predicate)` 唯一、13 个闭集谓词），
`episode_records` 是「某次聊天发生了什么」。两条都装不下用户今天教的那些东西
——一段语录、一个内部叫法、一条「以后你就这么说」的约定。硬塞进 `fact_records`
必须放宽唯一索引，那会毁掉人物画像的语义，所以独立成表。

* ``topic`` + 部分唯一索引 ``WHERE valid_to IS NULL``：同一话题只有一条 ACTIVE，
  第二次教同一个话题是 **supersede** 而不是插新行（今天 11:02→11:18 反复横跳
  「九十四劫 / 九十九次劫」就是这个场景）。
* ``superseded_by_id`` 自引用外键必须 ``DEFERRABLE INITIALLY DEFERRED``，
  否则版本链无法在同一事务内完成（`fact_records.superseded_by` 已踩过）。
* ``sensitivity`` / ``lock_state`` / ``consent`` 是分寸（D2）的落库形态：
  判定留在领域层，这张表只存结果，便于审计与回归。

Revision ID: d1a2b3c4e5f6
Revises: c0a1b2c3d4e5
Create Date: 2026-11-17 22:10:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "d1a2b3c4e5f6"
down_revision = "c0a1b2c3d4e5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_knowledge",
        sa.Column("knowledge_id", sa.Text(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("channel_instance_id", sa.Text(), nullable=False),
        sa.Column("agent_id", sa.Text(), nullable=False),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("sensitivity", sa.Text(), nullable=False),
        sa.Column("sensitivity_source", sa.Text(), nullable=False),
        sa.Column("lock_state", sa.Text(), nullable=False),
        sa.Column("consent", sa.Text(), nullable=False),
        sa.Column("taught_by", sa.Text(), nullable=False),
        sa.Column("source_message_id", sa.Text(), nullable=False),
        sa.Column("source_conversation_id", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("superseded_by_id", sa.Text(), nullable=True),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("length(body) BETWEEN 1 AND 4000", name="ck_knowledge_body_length"),
        sa.CheckConstraint(
            "kind IN ('quote', 'setting', 'rule', 'promise', 'definition', 'fact')",
            name="ck_knowledge_kind",
        ),
        sa.CheckConstraint(
            "sensitivity IN ('public', 'internal', 'private', 'secret')",
            name="ck_knowledge_sensitivity",
        ),
        sa.CheckConstraint(
            "sensitivity_source IN ('rule', 'model', 'user')",
            name="ck_knowledge_sensitivity_source",
        ),
        sa.CheckConstraint(
            "lock_state IN ('open', 'confirm', 'locked')", name="ck_knowledge_lock_state"
        ),
        sa.CheckConstraint(
            "consent IN ('granted', 'pending', 'denied')", name="ck_knowledge_consent"
        ),
        sa.CheckConstraint("version >= 1", name="ck_knowledge_version_positive"),
        sa.CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from", name="ck_knowledge_valid_interval"
        ),
        sa.ForeignKeyConstraint(
            ["superseded_by_id"],
            ["agent_knowledge.knowledge_id"],
            ondelete="SET NULL",
            deferrable=True,
            initially="DEFERRED",
        ),
    )
    # 同一话题只有一条 ACTIVE。教第二次是"改口"，不是"多记住一条"。
    op.create_index(
        "uq_agent_knowledge_active",
        "agent_knowledge",
        ["tenant_id", "channel_instance_id", "agent_id", "topic"],
        unique=True,
        postgresql_where=sa.text("valid_to IS NULL"),
    )
    op.create_index(
        "ix_agent_knowledge_taught_by",
        "agent_knowledge",
        ["tenant_id", "taught_by"],
        postgresql_where=sa.text("valid_to IS NULL"),
    )
    # 遗忘按来源消息反查：`purge_containing_text` 与"忘掉这条消息"都靠它。
    op.create_index("ix_agent_knowledge_source", "agent_knowledge", ["source_message_id"])


def downgrade() -> None:
    op.drop_index("ix_agent_knowledge_source", table_name="agent_knowledge")
    op.drop_index("ix_agent_knowledge_taught_by", table_name="agent_knowledge")
    op.drop_index("uq_agent_knowledge_active", table_name="agent_knowledge")
    op.drop_table("agent_knowledge")
