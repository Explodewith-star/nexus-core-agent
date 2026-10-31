"""审计码结构化 + 两处索引补齐

Revision ID: 0004
Revises: 0003
Create Date: 2026-10-31

三件事：

1. ``chat_actions.model_reason``：把模型自己给的理由从 ``reason_code`` 里分出来。
   原先审计码写成 ``model_suppressed:纯寒暄，无工作技术内容，不值得回复``——
   自由文本混进机器码，既不能 ``GROUP BY`` 统计，长度也不可控。
2. ``ix_chat_actions_target``：自动回复桥接用
   ``NOT EXISTS (chat_actions WHERE target_message_id = ...)`` 判断"这条消息
   决策过没有"，没有这个索引每轮扫描都要全表扫。
3. ``ix_messages_occurred_at``：同一处按时间窗扫未决策消息。

2 和 3 是 2026-10-30 补的，当时只改了模型和运行中的库，**漏了迁移**。
新环境从迁移建库会缺这两个索引，然后表现为"消息一多扫描就变慢"。
本次一并补上（``IF NOT EXISTS``，对已有库是幂等的）。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chat_actions", sa.Column("model_reason", sa.Text(), nullable=True))
    # 部分索引：no_reply 之外的动作同样可能没有目标消息，全量索引没必要。
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_chat_actions_target "
        "ON chat_actions (conversation_id, target_message_id) "
        "WHERE target_message_id IS NOT NULL"
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_messages_occurred_at ON messages (occurred_at)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_messages_occurred_at")
    op.execute("DROP INDEX IF EXISTS ix_chat_actions_target")
    op.drop_column("chat_actions", "model_reason")
