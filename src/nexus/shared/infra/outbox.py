"""事务性发件箱（平台级基础设施）。

Outbox 是平台通用模式，不属于任何业务模块，因此放在 shared 中：
业务模块可以依赖 shared，反之不可（见 .importlinter 的 shared-independent 契约）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import BigInteger, DateTime, Index, Integer, Text, func, select, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from nexus.shared.infra.db import Base

DEFAULT_STREAM = "nexus.events"


class OutboxRow(Base):
    """与业务写入同事务落库，由 relay 异步投递（至少一次）。"""

    __tablename__ = "outbox"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    aggregate_type: Mapped[str] = mapped_column(Text, nullable=False)
    aggregate_id: Mapped[str] = mapped_column(Text, nullable=False)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("ix_outbox_pending", "published_at", "next_attempt_at"),)


class OutboxRelay:
    """把未投递事件推送到 Redis Streams。

    消费端必须幂等；relay 只保证"不丢"，不保证"只一次"。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        redis: Redis,
        *,
        stream: str = DEFAULT_STREAM,
        batch_size: int = 100,
        max_backoff_seconds: int = 60,
    ) -> None:
        self._session_factory = session_factory
        self._redis = redis
        self._stream = stream
        self._batch_size = batch_size
        self._max_backoff = max_backoff_seconds

    async def run_once(self) -> int:
        """投递一批，返回成功条数。单个事件失败不中断整批。"""
        published = 0
        for row_id, event_type, payload in await self._claim_batch():
            try:
                await self._redis.xadd(
                    self._stream,
                    {"type": event_type, "payload": encode_payload(payload)},
                    maxlen=100_000,
                    approximate=True,
                )
            except Exception:
                await self._mark_failed(row_id)
                continue
            await self._mark_published(row_id)
            published += 1
        return published

    async def _claim_batch(self) -> list[tuple[int, str, dict[str, Any]]]:
        now = datetime.now(UTC)
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(OutboxRow.id, OutboxRow.event_type, OutboxRow.payload)
                    .where(
                        OutboxRow.published_at.is_(None),
                        OutboxRow.next_attempt_at <= now,
                    )
                    .order_by(OutboxRow.id)
                    .limit(self._batch_size)
                )
            ).all()
        return [(row.id, row.event_type, row.payload) for row in rows]

    async def _mark_published(self, row_id: int) -> None:
        async with self._session_factory() as session:
            await session.execute(
                update(OutboxRow)
                .where(OutboxRow.id == row_id)
                .values(published_at=datetime.now(UTC))
            )
            await session.commit()

    async def _mark_failed(self, row_id: int) -> None:
        async with self._session_factory() as session:
            row = await session.get(OutboxRow, row_id)
            if row is None:
                return
            backoff = min(self._max_backoff, 2 ** min(row.attempts, 6))
            row.attempts = row.attempts + 1
            row.next_attempt_at = datetime.now(UTC) + timedelta(seconds=backoff)
            await session.commit()


def encode_payload(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
