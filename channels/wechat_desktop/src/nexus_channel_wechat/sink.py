"""事件出口：把 CanonicalEvent 交给平台。

* ``StdoutSink``：打印到标准输出（本地联调）；
* ``HttpSink``：POST 到平台 ``/internal/events``。

失败只记录并返回 False，**不重试**——重试由上层的幂等键保证安全，
而不是由通道层盲目重发。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol

import httpx

LOGGER = logging.getLogger("nexus.channel.wechat.sink")


class EventSink(Protocol):
    def emit(self, event: dict[str, Any]) -> bool:
        """返回是否被平台接受。"""
        ...


class StdoutSink:
    def __init__(self) -> None:
        self.accepted = 0

    def emit(self, event: dict[str, Any]) -> bool:
        print(json.dumps(event, ensure_ascii=False))
        self.accepted += 1
        return True


class HttpSink:
    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 10.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._url = f"{base_url.rstrip('/')}/internal/events"
        self._client = client or httpx.Client(timeout=timeout_seconds)
        self.accepted = 0
        self.rejected = 0

    def emit(self, event: dict[str, Any]) -> bool:
        try:
            response = self._client.post(self._url, json=event)
        except httpx.HTTPError as exc:
            LOGGER.error("投递失败：%s（event_id=%s）", exc, event.get("event_id"))
            self.rejected += 1
            return False

        if response.status_code >= 400:
            LOGGER.error(
                "平台拒绝：status=%s body=%s（event_id=%s）",
                response.status_code,
                response.text[:500],
                event.get("event_id"),
            )
            self.rejected += 1
            return False

        self.accepted += 1
        return True
