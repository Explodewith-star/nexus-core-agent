"""心智第三阶段：她的偏好（``agent_preferences``）

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-01

一张表：她从互动里**长出来**的偏好。

与种子偏好（`config/preferences/*.json`）分开存，理由和 persona 一样——
种子是**设定**（人可读、可 diff、可 review、可回滚），这是**经历**。
混在一起会让"她为什么喜欢这个"无法追溯。

**与 ``fact_records`` 物理隔离**：那是"用户说过的事实"，要能进证据池
被核验引用；她的偏好是她自己的，混进去会让门禁开始拿"她爱吃火锅"
去核验她的话。

``endorsers`` 是防回音室的关键：同一个话题要 **≥2 个不同的人**推荐过
才从 ``curious`` 转 ``like``。一个人重复三次不算——那只是他自己的爱好。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_preferences",
        sa.Column("agent_id", sa.Text(), primary_key=True),
        sa.Column("topic_key", sa.Text(), primary_key=True),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("strength", sa.Float(), nullable=False),
        sa.Column(
            "endorsers",
            sa.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column("seen_count", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("strength >= 0 AND strength <= 1", name="ck_pref_strength"),
        sa.CheckConstraint("seen_count >= 1", name="ck_pref_seen_positive"),
        sa.CheckConstraint("state IN ('curious', 'like', 'archived')", name="ck_pref_state"),
    )
    op.create_index(
        "ix_agent_preferences_state",
        "agent_preferences",
        ["agent_id", "state", "last_seen_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_agent_preferences_state", table_name="agent_preferences")
    op.drop_table("agent_preferences")
