"""通道主循环：轮询 → 映射 → 投递。

刻意保持"哑管道"：不含任何业务判断，也不调用模型。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from nexus_channel_wechat.messages import MessageSource, RawMessage
from nexus_channel_wechat.sink import EventSink

LOGGER = logging.getLogger("nexus.channel.wechat.agent")

Mapper = Callable[[RawMessage], dict[str, Any]]


class ChannelAgent:
    def __init__(
        self,
        *,
        source: MessageSource,
        mapper: Mapper,
        sink: EventSink,
        poll_interval_seconds: float = 2.0,
    ) -> None:
        self._source = source
        self._mapper = mapper
        self._sink = sink
        self._interval = poll_interval_seconds
        self.polls = 0
        self.emitted = 0

    def run_once(self) -> int:
        """轮询一次并投递。返回本次被接受的事件数。"""
        self.polls += 1
        messages = self._source.poll()
        if self.polls == 1:
            LOGGER.info("通道首轮轮询完成：messages=%d", len(messages))
        if not messages:
            return 0

        accepted = 0
        for raw in messages:
            event = self._mapper(raw)
            if self._sink.emit(event):
                accepted += 1
            else:
                LOGGER.warning("事件未被接受：%s", event.get("event_id"))

        self.emitted += accepted
        LOGGER.info("本轮 %d 条，接受 %d 条", len(messages), accepted)
        return accepted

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
