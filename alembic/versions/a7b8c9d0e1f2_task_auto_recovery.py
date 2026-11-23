"""task auto recovery marker

2026-11-23：**一条失败的观察任务会把整个会话永久冻结**。

机制：领取 chat 任务的 SQL 里有一道 fail-closed 屏障——同一会话只要存在
``pending/retry_wait/leased/failed/expired`` 的观察任务就不许领 chat 任务。
设计意图是"崩溃时宁可停住，等显式修复"，但 ``failed`` 是终态，
没有任何自动恢复路径。

真机后果（19:26）：西安桌游群一条 ``observe_turn`` 在第 3 次尝试后
``retry_exhausted``，于是该群 18:38 之后 **92 条消息全部堆在 pending**，
她一条都没决策，而日志里只有一行 WARNING。

修法（有限次自动恢复 + 恢复过就放行）：
* 新增 ``auto_recovered_at`` 记录"这条任务已经被自动重排过一次"；
* 调度器发现"会话有 chat backlog + 有未恢复过的失败观察任务"时重排它；
* 屏障只认 ``pending/retry_wait/leased``，以及**尚未自动恢复过**的
  ``failed/expired``。也就是说：失败一次 → 自动再试一次；再失败 → 不再阻塞
  （观察丢失，但会话继续运转）。

用新列而不是复用 ``last_error``：后者是**有界机器码**，往里塞计数会破坏
"错误码可以 GROUP BY"这条约束。

Revision ID: a7b8c9d0e1f2
Revises: f4c5d6e7f8a9
Create Date: 2026-11-23 20:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "a7b8c9d0e1f2"
down_revision = "f4c5d6e7f8a9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "conversation_tasks",
        sa.Column("auto_recovered_at", sa.DateTime(timezone=True), nullable=True),
    )
    # 恢复扫描只看"失败的观察任务"，给它一条窄索引，避免每次全表扫。
    op.create_index(
        "ix_conversation_tasks_recoverable",
        "conversation_tasks",
        ["tenant_id", "conversation_id"],
        postgresql_where=sa.text(
            "pool = 'enhancement' AND state IN ('failed', 'expired') AND auto_recovered_at IS NULL"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_conversation_tasks_recoverable", table_name="conversation_tasks")
    op.drop_column("conversation_tasks", "auto_recovered_at")
