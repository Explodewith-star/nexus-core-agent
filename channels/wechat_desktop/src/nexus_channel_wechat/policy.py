"""Refresh and apply the platform's chat access policy."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from nexus_channel_wechat.platform_http import platform_client

LOGGER = logging.getLogger("nexus.channel.wechat.policy")


@dataclass(frozen=True)
class ChatAccessPolicy:
    allow: frozenset[str]
    deny: frozenset[str]
    empty_means_all: bool
    creator_chat_id: str | None = None
    fail_closed: bool = False

    def allows(self, chat_id: str) -> bool:
        if self.creator_chat_id and chat_id == self.creator_chat_id:
            return True
        if chat_id in self.deny or self.fail_closed:
            return False
        if self.empty_means_all:
            return True
        if self.allow:
            return chat_id in self.allow
        return False


class PolicyRefresher:
    """Fetch a versioned policy, retaining stale data only for a bounded interval."""

    def __init__(
        self,
        *,
        platform_url: str,
        tenant_id: str,
        channel_instance_id: str,
        token: str,
        fallback_whitelist: tuple[str, ...],
        creator_chat_id: str = "",
        refresh_seconds: float = 30.0,
        max_stale_seconds: float = 300.0,
        client: httpx.Client | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        timeout_seconds: float = 3.0,
    ) -> None:
        self._url = f"{platform_url.rstrip('/')}/internal/access/policy"
        self._tenant_id = tenant_id
        self._channel_instance_id = channel_instance_id
        self._token = token
        self._creator_chat_id = creator_chat_id or None
        self._refresh_seconds = refresh_seconds
        self._max_stale_seconds = max_stale_seconds
        self._monotonic = monotonic
        self._client = client or platform_client(platform_url, timeout_seconds=timeout_seconds)
        self._owns_client = client is None
        allow = set(fallback_whitelist)
        if self._creator_chat_id:
            allow.add(self._creator_chat_id)
        self._fallback = ChatAccessPolicy(
            allow=frozenset(allow),
            deny=frozenset(),
            empty_means_all=not fallback_whitelist,
            creator_chat_id=self._creator_chat_id,
        )
        self._last_good: ChatAccessPolicy | None = None
        self._last_success_at: float | None = None
        self._next_refresh_at = 0.0
        self._etag: str | None = None

    def current_policy(self) -> ChatAccessPolicy:
        now = self._monotonic()
        if now >= self._next_refresh_at:
            self._next_refresh_at = now + self._refresh_seconds
            self._refresh(now)

        if self._last_success_at is None:
            return self._fallback
        if now - self._last_success_at > self._max_stale_seconds:
            LOGGER.error(
                "策略已超过最大缓存时间，按 fail-closed 过滤",
                extra={"channel_instance_id": self._channel_instance_id},
            )
            return ChatAccessPolicy(
                allow=frozenset(),
                deny=frozenset(),
                empty_means_all=False,
                creator_chat_id=self._creator_chat_id,
                fail_closed=True,
            )
        if self._last_good is None:
            return self._fallback
        return self._last_good

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def fetch_policy(self) -> tuple[ChatAccessPolicy, str]:
        response = self._client.get(
            self._url,
            params={"tenant_id": self._tenant_id, "channel_instance_id": self._channel_instance_id},
            headers={"Authorization": f"Bearer {self._token}"},
        )
        response.raise_for_status()
        return _parse_policy(response.json(), expected_creator=self._creator_chat_id)

    def _refresh(self, now: float) -> None:
        try:
            policy, etag = self.fetch_policy()
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            LOGGER.warning(
                "策略拉取失败：沿用未过期策略；首次失败回退环境白名单：%s",
                exc,
                extra={"channel_instance_id": self._channel_instance_id},
            )
            return

        self._last_success_at = now
        if etag != self._etag:
            self._last_good = policy
            self._etag = etag


def _parse_policy(payload: Any, *, expected_creator: str | None) -> tuple[ChatAccessPolicy, str]:
    if not isinstance(payload, Mapping):
        raise ValueError("策略响应不是对象")
    etag = payload.get("etag")
    allow = payload.get("allow")
    deny = payload.get("deny")
    empty_means_all = payload.get("empty_means_all")
    creator = payload.get("creator_chat_id")
    if not isinstance(etag, str) or not etag:
        raise ValueError("策略缺少 etag")
    if not isinstance(allow, list) or not all(isinstance(item, str) for item in allow):
        raise ValueError("策略 allow 格式非法")
    if not isinstance(deny, list) or not all(isinstance(item, str) for item in deny):
        raise ValueError("策略 deny 格式非法")
    if not isinstance(empty_means_all, bool):
        raise ValueError("策略 empty_means_all 格式非法")
    if creator is not None and not isinstance(creator, str):
        raise ValueError("策略 creator_chat_id 格式非法")
    if expected_creator and creator != expected_creator:
        raise ValueError("策略创造者与通道配置不一致")
    return (
        ChatAccessPolicy(
            allow=frozenset(allow),
            deny=frozenset(deny),
            empty_means_all=empty_means_all,
            creator_chat_id=creator or None,
        ),
        etag,
    )


__all__ = ["ChatAccessPolicy", "PolicyRefresher"]
