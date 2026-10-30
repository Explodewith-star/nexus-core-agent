"""identity 模块的持久化模型。

身份合并用 ``merged_into`` 而不是删除：合并必须可撤销（见开发设计思路 5.1）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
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


class IdentityAliasRow(Base):
    """历史昵称。带有效区间，用于解析旧消息里的称呼。"""

    __tablename__ = "identity_aliases"

    alias_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    identity_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("channel_identities.identity_id", ondelete="CASCADE"),
        nullable=False,
    )
    alias: Mapped[str] = mapped_column(Text, nullable=False)
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_identity_aliases_lookup", "identity_id", "valid_from"),)
