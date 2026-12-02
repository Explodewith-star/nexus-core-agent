"""Enforce the time, explicit roster and submission quota of a voice pilot."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from redis import Redis, RedisError

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.policy import PolicyRefresher
from nexus_channel_wechat.sender import SendResult

if TYPE_CHECKING:
    from nexus_channel_wechat.voice_out import VoiceSender

LOGGER = logging.getLogger(__name__)
_RESERVE = """
local now = tonumber(redis.call('TIME')[1])
if now < tonumber(ARGV[1]) or now >= tonumber(ARGV[2]) then return 'voice_window' end
local count = tonumber(redis.call('HGET', KEYS[1], 'count') or '0')
local last = tonumber(redis.call('HGET', KEYS[1], 'last') or '0')
if count >= tonumber(ARGV[3]) then return 'voice_daily_limit' end
if ARGV[4] == '0' and now - last < 900 then return 'voice_interval' end
redis.call('HSET', KEYS[1], 'count', count + 1, 'last', now)
redis.call('EXPIREAT', KEYS[1], tonumber(ARGV[2]) + 86400)
return 'ok'
"""


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("expected ISO timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("timestamp needs an explicit offset")
    return parsed


@dataclass(frozen=True)
class PilotWindow:
    start: datetime
    end: datetime
    stop_file: Path
    test_chat_id: str

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> PilotWindow | None:
        start = env.get("NEXUS_CHANNEL_VOICE_PILOT_START", "")
        end = env.get("NEXUS_CHANNEL_VOICE_PILOT_END", "")
        if not start and not end:
            return None
        opens, closes = _timestamp(start), _timestamp(end)
        if not 0 < (closes - opens).total_seconds() <= 24 * 3600:
            raise ValueError("voice pilot window must be within 24 hours")
        stop = env.get("NEXUS_CHANNEL_VOICE_PILOT_STOP_FILE", "")
        if not stop or not Path(stop).is_absolute():
            raise ValueError("voice pilot requires an absolute stop-file path")
        test_chat = env.get("NEXUS_CHANNEL_VOICE_TEST_CHAT_ID", "").strip()
        return cls(opens, closes, Path(stop), test_chat)


class VoicePilot:
    def __init__(self, config: ChannelConfig, window: PilotWindow, voice: VoiceSender) -> None:
        if not config.internal_api_token:
            raise ValueError("voice pilot requires the platform access policy")
        self._window = window
        self._voice = voice
        self._unrestricted_owner = (
            config.owner_channel_user_id if config.voice_owner_unlimited else ""
        )
        self._redis = Redis.from_url(
            config.redis_url, decode_responses=True, socket_connect_timeout=1, socket_timeout=2
        )
        self._policy = PolicyRefresher(
            platform_url=config.platform_url,
            tenant_id=config.tenant_id,
            channel_instance_id=config.channel_instance_id,
            token=config.internal_api_token,
            creator_chat_id=config.owner_channel_user_id,
            fallback_whitelist=(),
            client=httpx.Client(timeout=2),
        )
        self._prefix = (
            f"voice-pilot:{config.tenant_id}:{config.channel_instance_id}:"
            f"{int(window.start.timestamp())}"
        )

    def _freeze_roster(self, eligible: frozenset[str], etag: str) -> frozenset[str]:
        key = f"{self._prefix}:roster"
        frozen = self._redis.get(key)
        if frozen is None:
            roster = sorted(chat for chat in eligible if "@chatroom" not in chat)
            self._redis.set(
                key,
                json.dumps(roster),
                nx=True,
                exat=int(self._window.end.timestamp()) + 86400,
            )
            frozen = self._redis.get(key)
            LOGGER.info("voice.pilot_roster policy=%s count=%d", etag, len(roster))
        roster = json.loads(frozen) if frozen else []
        if not isinstance(roster, list) or not all(isinstance(chat, str) for chat in roster):
            raise ValueError("invalid frozen roster")
        return frozenset(roster)

    def prime(self) -> None:
        """Pin eligible members before enabling the pilot, including across restarts."""
        policy, etag = self._policy.fetch_policy()
        if policy.empty_means_all or not policy.allow:
            raise ValueError("voice pilot needs an explicit platform allowlist")
        self._freeze_roster(policy.allow - policy.deny, etag)

    def _check(self, chat_id: str, created: datetime, owner_request: bool) -> SendResult | None:
        window = self._window
        if owner_request and not 0 <= (datetime.now(UTC) - created).total_seconds() <= 120:
            return SendResult(ok=False, detail="voice_request_expired", declined=True)
        if not owner_request and not window.start <= created <= datetime.now(UTC) < window.end:
            return SendResult(ok=False, detail="voice_window", declined=True)
        if window.stop_file.exists():
            return SendResult(ok=False, detail="voice_pilot_paused", declined=True)
        if "@chatroom" in chat_id or (window.test_chat_id and chat_id != window.test_chat_id):
            return SendResult(ok=False, detail="voice_chat_outside_pilot", declined=True)
        policy, etag = self._policy.fetch_policy()
        if owner_request:
            if (
                policy.creator_chat_id != chat_id
                or chat_id not in policy.allow
                or chat_id in policy.deny
            ):
                return SendResult(
                    ok=False, detail="voice_access_revoked", declined=True, retryable=False
                )
            return None
        if policy.empty_means_all:
            return SendResult(ok=False, detail="voice_explicit_policy_required", declined=True)
        roster = self._freeze_roster(policy.allow - policy.deny, etag)
        if chat_id in policy.deny or (chat_id in roster and chat_id not in policy.allow):
            return SendResult(
                ok=False, detail="voice_access_revoked", declined=True, retryable=False
            )
        if chat_id not in roster:
            return SendResult(ok=False, detail="voice_chat_outside_pilot", declined=True)
        return None

    def send_response(self, chat_id: str, text: str, payload: dict[str, Any]) -> SendResult:
        hint = payload["ext"]["voice"]
        if hint.get("conversation_kind") != "direct" or not 6 <= len(text.strip()) <= 45:
            return SendResult(ok=False, detail="voice_ineligible_reply", declined=True)
        requested = hint.get("requested") == "true"
        owner_request = (
            requested
            and hint.get("owner_request") == "true"
            and chat_id == self._unrestricted_owner
        )
        if self._window.test_chat_id and not requested:
            return SendResult(ok=False, detail="voice_test_request_required", declined=True)
        count_key = f"{self._prefix}:chat:{chat_id}"
        limit = 1 if self._window.test_chat_id else 3
        try:
            created = _timestamp(payload.get("created_at"))
            source_at = _timestamp(hint.get("source_at"))
            if source_at > created:
                return SendResult(ok=False, detail="voice_invalid_source_time", declined=True)
            if not owner_request and source_at < self._window.start:
                return SendResult(ok=False, detail="voice_window", declined=True)
            decision = self._check(chat_id, created, owner_request)
            if decision is None and not owner_request:
                count, last = self._redis.hmget(count_key, "count", "last")
                if int(count or 0) >= limit:
                    decision = SendResult(ok=False, detail="voice_daily_limit", declined=True)
                elif not requested and datetime.now(UTC).timestamp() - int(last or 0) < 900:
                    decision = SendResult(ok=False, detail="voice_interval", declined=True)
        except (ValueError, OSError, RedisError, httpx.HTTPError):
            return SendResult(ok=False, detail="voice_policy_unavailable", declined=True)
        if decision is not None:
            return decision

        def reserve() -> SendResult | None:
            try:
                result = self._check(chat_id, created, owner_request)
                if result is not None or owner_request:
                    return result
                reason = self._redis.eval(
                    _RESERVE,
                    1,
                    count_key,
                    int(self._window.start.timestamp()),
                    int(self._window.end.timestamp()),
                    limit,
                    int(requested),
                )
                if reason == "ok":
                    return None
                return SendResult(ok=False, detail=str(reason), declined=True)
            except (ValueError, OSError, RedisError, httpx.HTTPError):
                return SendResult(ok=False, detail="voice_policy_unavailable", declined=True)

        result = self._voice.send(chat_id, text, before_submit=reserve)
        key = f"{self._prefix}:owner_unknown" if owner_request else f"{self._prefix}:unknown"
        try:
            if result.detail == "voice_communications_restore_failed":
                self._window.stop_file.touch()
            elif not (result.ok or result.skipped or result.declined or result.retryable):
                unknown = self._redis.incr(key)
                if owner_request:
                    self._redis.expire(key, 86400)
                else:
                    self._redis.expireat(key, int(self._window.end.timestamp()) + 86400)
                if unknown >= 2:
                    self._window.stop_file.touch()
            elif result.confirmed:
                self._redis.delete(key)
        except (OSError, RedisError):
            LOGGER.error("voice.pilot_stop_state_unavailable")
        LOGGER.info("voice.pilot_result detail=%s confirmed=%s", result.detail, result.confirmed)
        return result
