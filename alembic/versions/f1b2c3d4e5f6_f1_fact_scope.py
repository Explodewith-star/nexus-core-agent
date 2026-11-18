"""f1 fact scope

F1（人物事务事实记忆）的**唯一结构性改动**：给事实加"第三级命名空间"。

用户要的是「他英雄联盟王者、永劫无间会钩锁百裂、喜欢猫不喜欢狗」。
二维键 ``(subject, predicate)`` 表达不了"哪个游戏"这一层，于是历史上只能把
多个游戏的段位并集进一个字符串——真机上长成了
``fandom = 最爱玩的英雄：永劫无间·刘练、玩CF、喜欢古月方源``，**改不掉也读不准**。

* 新增 ``scope``：领域内的具体对象（游戏名 / 生活领域）。``''`` = 无下级对象。
* 唯一索引从 ``(tenant, subject, predicate)`` 换成
  ``(tenant, subject, predicate, scope, md5(lower(value)))``：
  - 换 scope 才能把不同游戏分开；
  - 把 value 纳入唯一键，**集合型谓词才能有多行**（这才是"删除刘练"变得可能的机制）。

``md5(lower(value))`` 而不是直接索引 value：事实值可能是几百字的文本，
进唯一索引既大又容易撞长度上限；摘要足够做去重。

Revision ID: f1b2c3d4e5f6
Revises: d1a2b3c4e5f6
Create Date: 2026-11-17 22:40:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f1b2c3d4e5f6"
down_revision = "d1a2b3c4e5f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "fact_records",
        sa.Column("scope", sa.Text(), nullable=False, server_default=sa.text("''")),
    )
    # 老索引是 (tenant, subject, predicate) 唯一；新索引多两列，必须先删。
    op.drop_index("uq_fact_records_active", table_name="fact_records")
    op.execute(
        """
        CREATE UNIQUE INDEX uq_fact_records_active
        ON fact_records (tenant_id, subject_identity_id, predicate, scope,
                         (md5(lower(value))))
        WHERE status = 'active'
        """
    )
    # 按 (人, 谓词, scope) 定向读取：渲染画像时几乎只用这个组合。
    op.create_index(
        "ix_fact_records_scope",
        "fact_records",
        ["tenant_id", "subject_identity_id", "predicate", "scope"],
    )


def downgrade() -> None:
    op.drop_index("ix_fact_records_scope", table_name="fact_records")
    op.drop_index("uq_fact_records_active", table_name="fact_records")
    # 回退前必须把同 (subject, predicate) 的重复 ACTIVE 行收敛掉，
    # 否则旧的三列唯一索引建不起来（这正是"集合必须多行"的证据）。
    op.execute(
        """
        UPDATE fact_records AS f
        SET status = 'superseded',
            valid_to = GREATEST(f.valid_from + interval '1 second', now())
        WHERE f.status = 'active'
          AND EXISTS (
            SELECT 1 FROM fact_records AS keep
            WHERE keep.tenant_id = f.tenant_id
              AND keep.subject_identity_id = f.subject_identity_id
              AND keep.predicate = f.predicate
              AND keep.status = 'active'
              AND keep.valid_from > f.valid_from
          )
        """
    )
    op.create_index(
        "uq_fact_records_active",
        "fact_records",
        ["tenant_id", "subject_identity_id", "predicate"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.drop_column("fact_records", "scope")
