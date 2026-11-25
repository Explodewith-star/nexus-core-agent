"""agent sticker shelf

2026-11-25：新增 ``agent_stickers``——她的**表情架**（见过什么、收过什么、为什么收）。

为什么需要一张新表，而不是继续用 ``.state/sticker_labels.json``：

* 那份 JSON 只有 ``md5 -> 4 个字的情绪词``，装不下"这张能替代哪几句人话"
  （``substitutes``）、"什么时候用"（``scene``）、"图上的字"（``on_image_text``）；
* 更关键的是**它存不了决策**：她为什么收这张、什么时候收的、收进来之后有没有
  真的用过。这些必须可查询——用户会问「这张是什么时候收藏的、为什么」。
* 文件丢了可以重新打标，决策丢了不可重建。

``state`` 的四态是一条流水线：``shadow``（只观察）→ ``pending``（想收）→
``favorited``（已在面板、可进候选）→ ``disabled``（停用）。只有 ``favorited``
会出现在生成时的候选里，所以"她能不能发"在这张表里只有一个事实来源。

``cool_until`` 只对自发收藏生效（刚收完立刻发是最强的机器指纹）；
管理员明确要求时它是 NULL —— 那种场景就是要立刻发。

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-11-25 22:30:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d4e5f6a7b8c9"
down_revision = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_stickers",
        sa.Column("md5", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("channel_instance_id", sa.Text(), nullable=False),
        sa.Column(
            "labels",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("source_kind", sa.Text(), server_default=sa.text("'panel'"), nullable=False),
        sa.Column("state", sa.Text(), server_default=sa.text("'shadow'"), nullable=False),
        sa.Column("score", sa.Numeric(4, 3), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "score_parts",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("reason_code", sa.Text(), server_default=sa.text("'manual'"), nullable=False),
        sa.Column("source_message_id", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("source_identity_id", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("favorited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cool_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("use_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("disabled_reason", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.CheckConstraint(
            "state IN ('shadow', 'pending', 'favorited', 'disabled')",
            name="ck_agent_sticker_state",
        ),
        sa.CheckConstraint(
            "source_kind IN ('panel', 'received', 'admin_order')",
            name="ck_agent_sticker_source",
        ),
        sa.CheckConstraint("score >= 0 AND score <= 1", name="ck_agent_sticker_score"),
        sa.PrimaryKeyConstraint("md5", name="agent_stickers_pkey"),
    )
    op.create_index(
        "ix_agent_stickers_state",
        "agent_stickers",
        ["tenant_id", "channel_instance_id", "state"],
    )


def downgrade() -> None:
    op.drop_index("ix_agent_stickers_state", table_name="agent_stickers")
    op.drop_table("agent_stickers")
