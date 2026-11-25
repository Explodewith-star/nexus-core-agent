"""把"收藏夹里已有的表情"同步进表情架，并把标签写进向量索引。

**为什么启动时必须做**：检索的 SQL 是 ``embeddings JOIN agent_stickers``——
架子上没有行，候选就恒为空，于是每一轮都退回"全目录标签清单"，
表现为"V2 看起来装了但没生效"。这是一个不会报错、也不会失败的静默退化，
所以同步必须在启动时**显式**做一次，并且日志里能看到条数。

同步是**幂等**的：老行只补标签/来源，**不改 state**——已经 ``favorited`` 的
不能被"又同步了一次"退回 ``shadow``（那等于把她收好的表情悄悄下架）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import datetime

import structlog

from nexus.modules.conversation.application.ports import (
    StickerRetriever,
    StickerShelfWriter,
)
from nexus.modules.conversation.domain.sticker_shelf import (
    StickerLabel,
    StickerSource,
    StickerState,
)
from nexus.shared.application.clock import Clock

_log = structlog.get_logger(__name__)


async def sync_panel_stickers(
    *,
    writer: StickerShelfWriter,
    retriever: StickerRetriever,
    labels: Mapping[str, StickerLabel],
    tenant_id: str,
    channel_instance_id: str,
    now: datetime,
) -> int:
    """把 ``labels``（收藏夹里有标签的那些）落进架子并索引。返回收录条数。"""
    if not labels:
        return 0
    for md5, label in labels.items():
        await writer.upsert_seen(
            md5=md5,
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            labels=label,
            source_kind=StickerSource.PANEL,
            seen_at=now,
            state=StickerState.FAVORITED,
        )
    # 索引单独一遍：``upsert_seen`` 里也会索引，但那样是"一条一次请求"。
    # 这里是启动路径，一次批量更省时间与调用。
    await retriever.index(tenant_id=tenant_id, items=labels)
    return len(labels)


class StickerShelfSync:
    """标签文件变了就同步一次（**不用重启平台**）。

    **为什么必须有它**：通道给新收藏的表情补完标之后写回 ``sticker_labels.json``，
    而"收藏夹 → 架子"的同步原本只在启动时做一次。结果是**加一张收藏 → 打标成功
    → 检索仍然看不到它**，直到下次重启——这正是"自动化了却还是要手动重启"的
    那种假自动化。2026-11-25 上线当晚就撞到了：脚本把 7 张最常用的标签升级成
    V2 之后，架子上仍然只有 6 行。

    每秒 stat 一次文件是廉价的；真正贵的是嵌入调用，所以只在 **mtime 变化** 时才同步。
    """

    def __init__(
        self,
        *,
        writer: StickerShelfWriter,
        retriever: StickerRetriever,
        labels_loader: Callable[[], tuple[float, Mapping[str, StickerLabel]]],
        tenant_id: str,
        channel_instance_id: str,
        clock: Clock,
    ) -> None:
        self._writer = writer
        self._retriever = retriever
        self._loader = labels_loader
        self._tenant_id = tenant_id
        self._channel_instance_id = channel_instance_id
        self._clock = clock
        self._seen_mtime = 0.0

    async def maybe_sync(self) -> int:
        try:
            mtime, labels = self._loader()
        except Exception as exc:  # 增强项：读不到就是没有新标签
            _log.warning("sticker.sync_loader_failed", error_type=type(exc).__name__)
            return 0
        if mtime <= 0 or mtime == self._seen_mtime or not labels:
            return 0
        try:
            synced = await sync_panel_stickers(
                writer=self._writer,
                retriever=self._retriever,
                labels=labels,
                tenant_id=self._tenant_id,
                channel_instance_id=self._channel_instance_id,
                now=self._clock.now(),
            )
        except Exception as exc:
            # 记 mtime 只在成功之后：失败要能在下一轮重试。
            _log.warning("sticker.sync_failed", error_type=type(exc).__name__)
            return 0
        self._seen_mtime = mtime
        return synced

    async def run_forever(self, *, interval_seconds: float, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                synced = await self.maybe_sync()
            except Exception as exc:  # pragma: no cover - 兜底，别让后台任务死掉
                _log.warning("sticker.sync_loop_failed", error_type=type(exc).__name__)
                synced = 0
            if synced:
                _log.info("app.sticker_shelf_resynced", count=synced)
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
            except TimeoutError:
                continue
