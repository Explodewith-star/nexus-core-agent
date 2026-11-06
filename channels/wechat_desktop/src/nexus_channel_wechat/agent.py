"""通道主循环：轮询 → 映射 → 投递。

刻意保持"哑管道"：不含任何业务判断，也不调用模型。
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from nexus_channel_wechat.media import DeferredMediaError
from nexus_channel_wechat.messages import MessageSource, RawMessage
from nexus_channel_wechat.sink import EventSink

LOGGER = logging.getLogger("nexus.channel.wechat.agent")

Mapper = Callable[[RawMessage], dict[str, Any]]
_MEDIA_RETRY_TIMEOUT_SECONDS = 15.0
_MAX_DEFERRED_PER_CHAT = 25


@dataclass
class _DeferredMessage:
    raw: RawMessage
    pending_since: float | None = None
    fallback_event: dict[str, Any] | None = None
    failure_code: str | None = None


class ChannelAgent:
    def __init__(
        self,
        *,
        source: MessageSource,
        mapper: Mapper,
        sink: EventSink,
        poll_interval_seconds: float = 2.0,
        media_retry_timeout_seconds: float = _MEDIA_RETRY_TIMEOUT_SECONDS,
        max_deferred_per_chat: int = _MAX_DEFERRED_PER_CHAT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be positive")
        if media_retry_timeout_seconds <= 0:
            raise ValueError("media_retry_timeout_seconds must be positive")
        if max_deferred_per_chat <= 0:
            raise ValueError("max_deferred_per_chat must be positive")
        self._source = source
        self._mapper = mapper
        self._sink = sink
        self._interval = poll_interval_seconds
        self._media_retry_timeout = media_retry_timeout_seconds
        self._max_deferred_per_chat = max_deferred_per_chat
        self._clock = clock
        self._deferred: dict[str, deque[_DeferredMessage]] = {}
        self.polls = 0
        self.emitted = 0

    def run_once(self) -> int:
        """轮询一次并投递。返回本次被接受的事件数。"""
        self.polls += 1
        accepted = self._retry_deferred(self._clock())
        messages = self._source.poll()
        if self.polls == 1:
            LOGGER.info("通道首轮轮询完成：messages=%d", len(messages))
        if not messages:
            return accepted

        for raw in messages:
            if raw.chat_id in self._deferred:
                accepted += self._append_deferred(_DeferredMessage(raw=raw), self._clock())
                continue
            accepted += self._map_and_emit(raw, self._clock())

        LOGGER.info("本轮 %d 条，接受 %d 条", len(messages), accepted)
        return accepted

    def _map_and_emit(self, raw: RawMessage, now: float) -> int:
        try:
            event = self._mapper(raw)
        except DeferredMediaError as error:
            item = _DeferredMessage(
                raw=raw,
                pending_since=now,
                fallback_event=error.fallback_event,
                failure_code=error.code,
            )
            LOGGER.info(
                "media.deferred message_id=%s timeout_seconds=%.1f",
                f"{raw.chat_id}:{raw.local_id}",
                self._media_retry_timeout,
            )
            return self._append_deferred(item, now)
        return self._emit(event)

    def _append_deferred(self, item: _DeferredMessage, now: float) -> int:
        queue = self._deferred.setdefault(item.raw.chat_id, deque())
        accepted = 0
        if len(queue) >= self._max_deferred_per_chat:
            oldest = queue.popleft()
            try:
                event = self._mapper(oldest.raw)
            except DeferredMediaError as error:
                event = error.fallback_event
                code = error.code
            else:
                code = "queue_full"
            LOGGER.error(
                "media.deferred_queue_full message_id=%s code=%s",
                f"{oldest.raw.chat_id}:{oldest.raw.local_id}",
                code,
            )
            accepted += self._emit(event)
        queue.append(item)
        return accepted

    def _retry_deferred(self, now: float) -> int:
        accepted = 0
        for chat_id in list(self._deferred):
            queue = self._deferred[chat_id]
            while queue:
                item = queue[0]
                try:
                    event = self._mapper(item.raw)
                except DeferredMediaError as error:
                    if item.pending_since is None:
                        item.pending_since = now
                    item.fallback_event = error.fallback_event
                    item.failure_code = error.code
                    waited = now - item.pending_since
                    if waited < self._media_retry_timeout:
                        break
                    LOGGER.warning(
                        "media.deferred_expired message_id=%s code=%s waited_seconds=%.1f",
                        f"{item.raw.chat_id}:{item.raw.local_id}",
                        error.code,
                        waited,
                    )
                    event = error.fallback_event
                accepted += self._emit(event)
                queue.popleft()
            if not queue:
                del self._deferred[chat_id]
        return accepted

    def _emit(self, event: dict[str, Any]) -> int:
        if not self._sink.emit(event):
            LOGGER.warning("事件未被接受：%s", event.get("event_id"))
            return 0
        self.emitted += 1
        return 1

    def run_forever(self, stop: threading.Event | None = None) -> None:
        LOGGER.info("通道启动：source=%s interval=%.1fs", self._source.describe(), self._interval)
        stopper = stop or threading.Event()
        try:
            while not stopper.is_set():
                self.run_once()
                stopper.wait(self._interval)
        except KeyboardInterrupt:
            LOGGER.info("收到中断，退出")
        finally:
            LOGGER.info("通道停止：polls=%d emitted=%d", self.polls, self.emitted)


def sleep_forever() -> None:
    while True:
        time.sleep(3600)
