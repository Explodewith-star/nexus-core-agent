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
        internal_api_token: str = "",
    ) -> None:
        self._url = f"{base_url.rstrip('/')}/internal/events"
        self._client = client or httpx.Client(timeout=timeout_seconds)
        self._headers = (
            {"Authorization": f"Bearer {internal_api_token}"} if internal_api_token else {}
        )
        self.accepted = 0
        self.rejected = 0

    def upload_image(self, event: dict[str, Any], data: bytes) -> dict[str, Any]:
        if not self._headers:
            raise ValueError("image_upload_token_missing")
        response = self._client.post(
            self._url.removesuffix("/events") + "/media/images",
            params={
                "tenant_id": event["scope"]["tenant_id"],
                "channel_instance_id": event["channel"]["channel_instance_id"],
                "conversation_id": event["conversation"]["conversation_id"],
                "sender_channel_user_id": event["sender"]["channel_user_id"],
                "message_id": event["message"]["message_id"],
            },
            content=data,
            headers={**self._headers, "Content-Type": "application/octet-stream"},
        )
        response.raise_for_status()
        body = response.json()
        if (
            not isinstance(body, dict)
            or not isinstance(body.get("media_ref"), str)
            or not body["media_ref"].startswith("image:")
            or body.get("mime_type") not in {"image/png", "image/jpeg"}
            or not isinstance(body.get("width"), int)
            or not isinstance(body.get("height"), int)
        ):
            raise ValueError("image_upload_response_invalid")
        return {
            "type": "image",
            "media_ref": body["media_ref"],
            "mime_type": body["mime_type"],
            "width": body["width"],
            "height": body["height"],
        }

    def emit(self, event: dict[str, Any]) -> bool:
        try:
            response = self._client.post(self._url, json=event, headers=self._headers)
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
