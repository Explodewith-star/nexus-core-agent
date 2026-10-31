"""事务性发件箱（平台级基础设施）。

Outbox 是平台通用模式，不属于任何业务模块，因此放在 shared 中：
业务模块可以依赖 shared，反之不可（见 .importlinter 的 shared-independent 契约）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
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

    async def run_forever(
        self,
        *,
        interval_seconds: float = 1.0,
        stop: asyncio.Event | None = None,
    ) -> None:
        """循环投递，直到 ``stop`` 被设置。

        单批失败只记日志并继续：relay 死了会让整个系统的回复永久卡在
        outbox 里，宁可重试也不要退出。真正的重试节奏由
        ``next_attempt_at`` 的指数退避控制，这里只控制扫描频率。
        """
        log = structlog.get_logger(__name__)
        while stop is None or not stop.is_set():
            try:
                published = await self.run_once()
            except Exception:
                log.exception("outbox.relay.batch_failed")
            else:
                if published:
                    log.info("outbox.relay.published", count=published, stream=self._stream)
            await _wait_or_stop(interval_seconds, stop)
        log.info("outbox.relay.stopped")

    async def run_once(self) -> int:
        """投递一批，返回成功条数。单个事件失败不中断整批。

        **整批在一个事务里完成"加锁领取 → 投递 → 标记"**。此前是三步各开一个
        session：两个实例会读到同一批未投递行，于是同一条事件被投递两次
        （TD-7）。``FOR UPDATE SKIP LOCKED`` 让并发实例各拿各的行而不是排队，
        锁一直持有到 commit，所以不会有人捡到别人正在发的行。

        代价：Redis 慢时行锁会持有更久。这里只锁 ``outbox`` 的已有行，
        业务侧插入新行不受影响；且 ``SKIP LOCKED`` 保证其他实例直接跳过
        被锁的行去取后面的，不会被卡住。
        """
        published = 0
        async with self._session_factory() as session:
            now = datetime.now(UTC)
            rows = (
                await session.execute(
                    select(OutboxRow.id, OutboxRow.event_type, OutboxRow.payload)
                    .where(
                        OutboxRow.published_at.is_(None),
                        OutboxRow.next_attempt_at <= now,
                    )
                    .order_by(OutboxRow.id)
                    .limit(self._batch_size)
                    .with_for_update(skip_locked=True)
                )
            ).all()

            for row in rows:
                try:
                    await self._redis.xadd(
                        self._stream,
                        {"type": row.event_type, "payload": encode_payload(row.payload)},
                        maxlen=100_000,
                        approximate=True,
                    )
                except Exception:
                    await self._backoff(session, row.id)
                    continue
                await session.execute(
                    update(OutboxRow)
                    .where(OutboxRow.id == row.id)
                    .values(published_at=datetime.now(UTC))
                )
                published += 1

            await session.commit()
        return published

    async def _backoff(self, session: AsyncSession, row_id: int) -> None:
        """投递失败：递增次数并按指数退避推迟下次尝试。

        在**调用方的事务**里执行：失败的行本来就已经被本事务锁住，
        另开 session 会撞上自己持有的行锁。
        """
        row = await session.get(OutboxRow, row_id)
        if row is None:
            return
        backoff = min(self._max_backoff, 2 ** min(row.attempts, 6))
        row.attempts = row.attempts + 1
        row.next_attempt_at = datetime.now(UTC) + timedelta(seconds=backoff)


def encode_payload(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


async def _wait_or_stop(seconds: float, stop: asyncio.Event | None) -> None:
    """等待，但可被 ``stop`` 提前唤醒，避免关闭时要等满一个轮询周期。"""
    if stop is None:
        await asyncio.sleep(seconds)
        return
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)
