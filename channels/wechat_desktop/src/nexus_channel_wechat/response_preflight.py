"""Last-moment source validity check before a channel sends a reply."""

from __future__ import annotations

from typing import Any

import httpx

from nexus_channel_wechat.platform_http import platform_client


class SourcePreflightUnavailableError(RuntimeError):
    """The platform could not answer whether the reply source is still valid."""


class SourcePreflightRejectedError(RuntimeError):
    """The preflight request is invalid or cannot be authorized."""


class HttpResponseSourcePreflight:
    def __init__(
        self,
        platform_url: str,
        *,
        token: str,
        client: httpx.Client | None = None,
        timeout_seconds: float = 3.0,
    ) -> None:
        self._url = f"{platform_url.rstrip('/')}/internal/responses/preflight"
        self._client = client or platform_client(platform_url, timeout_seconds=timeout_seconds)
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}

    def __call__(self, payload: dict[str, Any]) -> bool:
        if not self._headers:
            raise SourcePreflightRejectedError("internal_api_token_missing")
        scope = payload.get("scope")
        channel = payload.get("channel")
        reply_to = payload.get("reply_to")
        ext = payload.get("ext")
        if (
            not isinstance(scope, dict)
            or not isinstance(channel, dict)
            or not isinstance(reply_to, dict)
        ):
            raise SourcePreflightRejectedError("response_source_coordinates_missing")
        refs = ext.get("memory_source_refs", []) if isinstance(ext, dict) else []
        if (
            not isinstance(refs, list)
            or len(refs) > 512
            or any(not isinstance(ref, str) or not ref for ref in refs)
        ):
            raise SourcePreflightRejectedError("memory_source_refs_invalid")
        values = (
            scope.get("tenant_id"),
            payload.get("conversation_id"),
            channel.get("channel_instance_id"),
            reply_to.get("message_id"),
            payload.get("response_id"),
        )
        if not all(isinstance(value, str) and value for value in values):
            raise SourcePreflightRejectedError("response_source_coordinates_invalid")
        tenant_id, conversation_id, channel_instance_id, source_message_id, response_id = values
        try:
            response = self._client.post(
                self._url,
                headers=self._headers,
                json={
                    "tenant_id": tenant_id,
                    "conversation_id": conversation_id,
                    "channel_instance_id": channel_instance_id,
                    "source_message_id": source_message_id,
                    "response_id": response_id,
                    "source_refs": refs,
                },
            )
        except httpx.RequestError as exc:
            raise SourcePreflightUnavailableError(type(exc).__name__) from exc
        if response.status_code in {408, 425, 429} or response.status_code >= 500:
            raise SourcePreflightUnavailableError(f"http_{response.status_code}")
        if response.status_code != 200:
            raise SourcePreflightRejectedError(f"http_{response.status_code}")
        try:
            result = response.json()
        except ValueError as exc:
            raise SourcePreflightRejectedError("response_body_invalid") from exc
        if not isinstance(result, dict):
            raise SourcePreflightRejectedError("response_body_invalid")
        sendable = result.get("sendable")
        if not isinstance(sendable, bool):
            raise SourcePreflightRejectedError("response_body_invalid")
        return sendable
