"""identity 模块的持久化模型。

身份合并用 ``merged_into`` 而不是删除：合并必须可撤销（见开发设计思路 5.1）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from nexus.shared.infra.db import Base


class PersonRow(Base):
    """跨渠道的自然人。合并时指向保留者，不物理删除。"""

    __tablename__ = "persons"

    person_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str | None] = mapped_column(Text)
    merged_into: Mapped[str | None] = mapped_column(
        Text, ForeignKey("persons.person_id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))

    __table_args__ = (Index("ix_persons_tenant_active", "tenant_id", "person_id"),)


class ChannelIdentityRow(Base):
    """渠道账号 → 平台身份的映射。``channel_user_id`` 是适配器提供的原始 ID。"""

    __tablename__ = "channel_identities"

    identity_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    person_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("persons.person_id", ondelete="SET NULL")
    )
    channel_type: Mapped[str] = mapped_column(Text, nullable=False)
    channel_instance_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str | None] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "channel_instance_id",
            "channel_user_id",
            name="uq_channel_identities_external",
        ),
        Index("ix_channel_identities_person", "person_id"),
    )


# 说明（2026-11-25 死表处置）：这里曾经有 ``IdentityAliasRow`` -> ``identity_aliases``。
# 它从建表起 **0 行、也没有任何写入方**：称呼的实际落点是会话模块的
# ``person_aliases``（带渠道实例维度、有唯一约束、有 read/write 两条路径）。
# 于是"改称呼"这件事只会改一处，而另一处永远查不到东西——那正是
# 2026-11-24「问少萝是谁她答不知道」的成因（当时读的是第三张表 social_names）。
# 表已由迁移 c3d4e5f6a7b8 删除；**别再建第二张称呼表**。
