"""f4 person aliases

G4（2026-11-18）：**把人叫过的名字落下来**。

真机证据：09:22 群里「这位就是松洋师傅，除此之外你可以叫他孬蛋」→ 当轮认得；
10:02 换个会话问「李孬蛋是谁」→「没听过这号人」。因为"孬蛋 = 松洋师傅 = 某个 wxid"
这件事**没有任何落点**，只活在那一轮的上下文里。

为什么挂 ``channel_user_id`` 而不是 ``person_id``：
``persons`` 目前是 1:1 回填，跨渠道合并尚未发生。直接挂 ``person_id`` 会把一个
未决定的问题提前固化；挂渠道 ID 不阻塞将来合并（合并时一次 UPDATE 即可）。

唯一键是自然主键 ``(tenant, channel_instance, alias, channel_user_id)``，
确定性、幂等——同一个介绍说两次不会产生两行。

Revision ID: f4c5d6e7f8a9
Revises: f1b2c3d4e5f6
Create Date: 2026-11-18 19:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f4c5d6e7f8a9"
down_revision = "f1b2c3d4e5f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "person_aliases",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("channel_instance_id", sa.Text(), nullable=False),
        sa.Column("alias", sa.Text(), nullable=False),
        sa.Column("channel_user_id", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Float(), server_default=sa.text("1.0"), nullable=False),
        sa.Column("source_message_id", sa.Text(), nullable=False),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("length(alias) BETWEEN 1 AND 12", name="ck_alias_length"),
        sa.CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_alias_confidence"),
        sa.CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from", name="ck_alias_valid_interval"
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id",
            "channel_instance_id",
            "alias",
            "channel_user_id",
            name="pk_person_aliases",
        ),
    )
    # 反查用：给一个称呼，找出它指向谁。这是 who_is 工具的主路径。
    op.create_index(
        "ix_aliases_lookup",
        "person_aliases",
        ["tenant_id", "channel_instance_id", "alias"],
        postgresql_where=sa.text("valid_to IS NULL"),
    )
    # 正查用：给一个人，列出他所有称呼（渲染画像时用）。
    op.create_index(
        "ix_aliases_person",
        "person_aliases",
        ["tenant_id", "channel_instance_id", "channel_user_id"],
        postgresql_where=sa.text("valid_to IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_aliases_person", table_name="person_aliases")
    op.drop_index("ix_aliases_lookup", table_name="person_aliases")
    op.drop_table("person_aliases")
