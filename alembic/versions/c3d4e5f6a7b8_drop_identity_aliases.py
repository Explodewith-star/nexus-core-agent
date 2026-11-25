"""drop dead identity_aliases table

2026-11-25 死表处置（第三件）。

``identity_aliases`` 从建表起 **0 行、全库没有任何写入方**（``IdentityAliasRow``
只被定义过，没有任何 insert）。称呼的实际落点是会话模块的 ``person_aliases``：
带渠道实例维度、``(tenant, instance, alias, channel_user_id)`` 唯一约束、
读写两条路径都在用。

留着一张"看起来才是正统"的空表，代价是真实的：2026-11-24 排查"她不认识少萝"
时，第一反应就是去看这张表；而真正的成因是另一处读错了 ``social_names``。
**一张概念只允许有一张表**——这是本迁移唯一的目的。

删除前确认（2026-11-25）：
* ``grep -r IdentityAliasRow src tests scripts`` 只剩模型定义本身；
* ``SELECT count(*) FROM identity_aliases`` = 0；
* 迁移链上没有任何后续迁移引用它。

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-11-25 21:30:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c3d4e5f6a7b8"
down_revision = "b2c3d4e5f6a7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("ix_identity_aliases_lookup", table_name="identity_aliases")
    op.drop_table("identity_aliases")


def downgrade() -> None:
    # 恢复"能装数据"的形状，但**不恢复任何写入方**：这张表本来就是空的。
    op.create_table(
        "identity_aliases",
        sa.Column("alias_id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("identity_id", sa.Text(), nullable=False),
        sa.Column("alias", sa.Text(), nullable=False),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["identity_id"], ["channel_identities.identity_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("alias_id"),
    )
    op.create_index("ix_identity_aliases_lookup", "identity_aliases", ["identity_id", "valid_from"])
