"""治理相关持久化模型：审计日志。

审计表**只追加**，永不更新或删除。遗忘请求要求删除用户数据，
但"我们收到过遗忘请求并执行了"这一事实必须留痕——否则无法自证合规。

数据库层用 ``REVOKE UPDATE, DELETE`` 强制（见 migration 0003）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Index, Text, func, insert, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from nexus.shared.application.audit import AuditEntry
from nexus.shared.infra.db import Base

__all__ = ["AuditLogRow", "SqlAuditTrail"]


class AuditLogRow(Base):
    __tablename__ = "audit_log"

    audit_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    actor_type: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target_type: Mapped[str | None] = mapped_column(Text)
    target_id: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    reason_code: Mapped[str | None] = mapped_column(Text)
    trace_id: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_audit_log_tenant_time", "tenant_id", "occurred_at"),
        Index("ix_audit_log_trace", "trace_id"),
    )


class SqlAuditTrail:
    """``AuditTrail`` 的实现。**只有 append，没有 update / delete**。

    这不只是编码约定：数据库层已对应用角色 ``REVOKE UPDATE, DELETE``，
    真去改会直接报权限错误。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def append(self, entry: AuditEntry) -> None:
        values: dict[str, Any] = {
            "tenant_id": entry.tenant_id,
            "actor_type": entry.actor_type,
            "actor_id": entry.actor_id,
            "action": entry.action,
            "target_type": entry.target_type,
            "target_id": entry.target_id,
            "outcome": entry.outcome,
            "reason_code": entry.reason_code,
            "trace_id": entry.trace_id,
            "detail": dict(entry.detail),
        }
        if entry.occurred_at is not None:
            values["occurred_at"] = entry.occurred_at
        async with self._session_factory() as session:
            await session.execute(insert(AuditLogRow).values(**values))
            await session.commit()
