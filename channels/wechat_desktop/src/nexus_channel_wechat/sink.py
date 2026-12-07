"""事件出口：把 CanonicalEvent 交给平台。

* ``StdoutSink``：打印到标准输出（本地联调）；
* ``HttpSink``：POST 到平台 ``/internal/events``。

**失败要分类，不能一律丢弃**（2026-11-25 加）：原先 ``emit`` 只返回 bool，
上层拿到 ``False`` 就 ``popleft``——超时和 409 冲突都算"这条不要了"，
于是那几条消息平台永远收不到，模型永远不知道有人说过话。当天实测丢 3 条
（``投递失败：timed out`` 2 次 + ``平台拒绝 409 concurrency_conflict`` 1 次）。

现在 ``emit`` 返回三态：``ACCEPTED`` / ``RETRYABLE`` / ``REJECTED``。
判据与回复侧同一条规矩：网络抖动与"服务端一时忙"可以重来，
"请求本身有问题"（4xx 语义错误）重来一万次也一样。
"""

from __future__ import annotations

import json
import logging
from enum import StrEnum
from typing import Any, Protocol

import httpx

from nexus_channel_wechat.platform_http import platform_client

LOGGER = logging.getLogger("nexus.channel.wechat.sink")

#: 值得重投的状态码。409 是平台侧"会话被其他事务修改"，等一拍就能过；
#: 408/425 是明确的"稍后再试"；429/5xx 是限流与服务端故障。
_RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})


class EmitResult(StrEnum):
    ACCEPTED = "accepted"
    RETRYABLE = "retryable"
    REJECTED = "rejected"


class EventSink(Protocol):
    def emit(self, event: dict[str, Any]) -> EmitResult:
        """返回投递结果（见 ``EmitResult``）。"""
        ...


class StdoutSink:
    def __init__(self) -> None:
        self.accepted = 0

    def emit(self, event: dict[str, Any]) -> EmitResult:
        print(json.dumps(event, ensure_ascii=False))
        self.accepted += 1
        return EmitResult.ACCEPTED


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
        self._client = client or platform_client(base_url, timeout_seconds=timeout_seconds)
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

    def emit(self, event: dict[str, Any]) -> EmitResult:
        try:
            response = self._client.post(self._url, json=event, headers=self._headers)
        except httpx.HTTPError as exc:
            LOGGER.error("投递失败：%s（event_id=%s）", exc, event.get("event_id"))
            self.rejected += 1
            return EmitResult.RETRYABLE

        if response.status_code >= 400:
            retryable = response.status_code in _RETRYABLE_STATUS
            LOGGER.log(
                logging.WARNING if retryable else logging.ERROR,
                "平台拒绝：status=%s%s body=%s（event_id=%s）",
                response.status_code,
                "（可重投）" if retryable else "",
                response.text[:500],
                event.get("event_id"),
            )
            self.rejected += 1
            return EmitResult.RETRYABLE if retryable else EmitResult.REJECTED

        self.accepted += 1
        return EmitResult.ACCEPTED
