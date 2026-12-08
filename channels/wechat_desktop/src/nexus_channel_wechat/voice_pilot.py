"""Enforce the voice schedule, live allowlist and daily submission quota."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, timezone
from pathlib import Path
from time import monotonic
from time import time as epoch_time
from typing import TYPE_CHECKING, Any

import httpx
from redis import Redis, RedisError

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.policy import PolicyRefresher
from nexus_channel_wechat.sender import SendResult

if TYPE_CHECKING:
    from nexus_channel_wechat.voice_out import VoiceSender

LOGGER = logging.getLogger(__name__)
BEIJING = timezone(timedelta(hours=8))
DAILY_LIMIT = 10
OWNER_DAILY_LIMIT = 100
_RESERVE = """
local now = tonumber(redis.call('TIME')[1])
if now < tonumber(ARGV[1]) or now >= tonumber(ARGV[2]) then return 'voice_window' end
local counts = redis.call('HMGET', KEYS[1], 'count', 'last')
if not counts[1] and KEYS[1] ~= KEYS[2] then
    local previous = redis.call('HMGET', KEYS[2], 'count', 'last')
    if tonumber(previous[2] or '0') >= tonumber(ARGV[6]) then counts = previous end
end
local count = tonumber(counts[1] or '0')
local last = tonumber(counts[2] or '0')
if count >= tonumber(ARGV[3]) then return 'voice_daily_limit' end
if ARGV[4] == '0' and now - last < 900 then return 'voice_interval' end
if ARGV[5] == '1' then
    redis.call('HSET', KEYS[1], 'count', count + 1, 'last', now)
    redis.call('EXPIREAT', KEYS[1], tonumber(ARGV[6]) + 172800)
end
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
    start: datetime | None
    end: datetime | None
    stop_file: Path
    test_chat_id: str

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> PilotWindow | None:
        start = env.get("NEXUS_CHANNEL_VOICE_PILOT_START", "")
        end = env.get("NEXUS_CHANNEL_VOICE_PILOT_END", "")
        continuous = env.get("NEXUS_CHANNEL_VOICE_CONTINUOUS_ENABLED", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        if not continuous and not start and not end:
            return None
        stop = env.get("NEXUS_CHANNEL_VOICE_PILOT_STOP_FILE", "")
        if not stop or not Path(stop).is_absolute():
            raise ValueError("voice output requires an absolute stop-file path")
        test_chat = env.get("NEXUS_CHANNEL_VOICE_TEST_CHAT_ID", "").strip()
        if continuous:
            if start.strip() or end.strip() or test_chat:
                raise ValueError("continuous voice requires empty pilot dates and test chat")
            return cls(None, None, Path(stop), "")
        opens, closes = _timestamp(start), _timestamp(end)
        if not 0 < (closes - opens).total_seconds() <= 24 * 3600:
            raise ValueError("voice pilot window must be within 24 hours")
        return cls(opens, closes, Path(stop), test_chat)


class VoicePilot:
    def __init__(self, config: ChannelConfig, window: PilotWindow, voice: VoiceSender) -> None:
        if not config.internal_api_token:
            raise ValueError("voice pilot requires the platform access policy")
        self._window = window
        self._voice = voice
        self._owner_chat_id = config.owner_channel_user_id
        self._owner_outside_window = config.voice_owner_unlimited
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
            timeout_seconds=2,
        )
        scope = f"{config.tenant_id}:{config.channel_instance_id}"
        self._quota_prefix = f"voice-quota:{scope}"
        period = int(window.start.timestamp()) if window.start is not None else "continuous"
        self._prefix = f"voice-pilot:{scope}:{period}"

    def send_response(self, chat_id: str, text: str, payload: dict[str, Any]) -> SendResult:
        response_id = payload.get("response_id")
        started = monotonic()

        def stage(name: str) -> None:
            LOGGER.info(
                "voice.stage response_id=%r stage=%s at_unix=%.3f elapsed_ms=%.1f",
                response_id,
                name,
                epoch_time(),
                (monotonic() - started) * 1000,
            )

        stage("admission_start")
        result = self._send_response(chat_id, text, payload, stage)
        LOGGER.info(
            "voice.pilot_result response_id=%r detail=%s confirmed=%s elapsed_ms=%.1f",
            response_id,
            result.detail,
            result.confirmed,
            (monotonic() - started) * 1000,
        )
        return result

    def _send_response(
        self, chat_id: str, text: str, payload: dict[str, Any], stage: Callable[[str], None]
    ) -> SendResult:
        hint = payload["ext"]["voice"]
        kind = "group" if chat_id.endswith("@chatroom") else "direct"
        if hint.get("conversation_kind") != kind or not 6 <= len(text.strip()) <= 45:
            return SendResult(ok=False, detail="voice_ineligible_reply", declined=True)
        requested = hint.get("requested") == "true"
        owner_request = (
            kind == "direct"
            and requested
            and hint.get("owner_request") == "true"
            and chat_id == self._owner_chat_id
            and self._owner_outside_window
        )
        try:
            created = _timestamp(payload.get("created_at"))
            source_at = _timestamp(hint.get("source_at"))
        except ValueError:
            return SendResult(ok=False, detail="voice_policy_unavailable", declined=True)
        if source_at > created:
            return SendResult(ok=False, detail="voice_invalid_source_time", declined=True)

        def check(*, reserve: bool) -> SendResult | None:
            try:
                return self._check(chat_id, created, source_at, requested, owner_request, reserve)
            except (ValueError, OSError, RedisError, httpx.HTTPError):
                return SendResult(ok=False, detail="voice_policy_unavailable", declined=True)

        decision = check(reserve=False)
        if decision is not None:
            return decision
        stage("admitted")
        result = self._voice.send(
            chat_id, text, before_submit=lambda: check(reserve=True), stage=stage
        )
        key = f"{self._prefix}:owner_unknown" if owner_request else f"{self._prefix}:unknown"
        try:
            if result.detail == "voice_communications_restore_failed":
                self._window.stop_file.touch()
            elif not (result.ok or result.skipped or result.declined or result.retryable):
                unknown = self._redis.incr(key)
                if owner_request or self._window.end is None:
                    self._redis.expire(key, 86400)
                else:
                    self._redis.expireat(key, int(self._window.end.timestamp()) + 86400)
                if unknown >= 2:
                    self._window.stop_file.touch()
            elif result.confirmed:
                self._redis.delete(key)
        except (OSError, RedisError):
            LOGGER.error("voice.pilot_stop_state_unavailable")
        return result

    def _check(
        self,
        chat_id: str,
        created: datetime,
        source_at: datetime,
        requested: bool,
        owner_request: bool,
        reserve: bool,
    ) -> SendResult | None:
        window = self._window
        if window.stop_file.exists():
            return SendResult(ok=False, detail="voice_pilot_paused", declined=True)
        if window.test_chat_id:
            if chat_id != window.test_chat_id:
                return SendResult(ok=False, detail="voice_chat_outside_pilot", declined=True)
            if not requested:
                return SendResult(ok=False, detail="voice_test_request_required", declined=True)
        policy, _ = self._policy.fetch_policy()
        if policy.empty_means_all:
            return SendResult(ok=False, detail="voice_explicit_policy_required", declined=True)
        if chat_id in policy.deny or chat_id not in policy.allow:
            return SendResult(
                ok=False, detail="voice_access_revoked", declined=True, retryable=False
            )
        owner = not chat_id.endswith("@chatroom") and (
            chat_id == self._owner_chat_id == policy.creator_chat_id
        )
        outside_window = owner and owner_request and not window.test_chat_id
        now = datetime.now(UTC)
        day_start = datetime.combine(now.astimezone(BEIJING).date(), time.min, tzinfo=BEIJING)
        start, end = day_start, day_start + timedelta(days=1)
        if outside_window:
            if not source_at <= created <= now <= source_at + timedelta(seconds=120):
                return SendResult(ok=False, detail="voice_request_expired", declined=True)
        elif window.start is not None and window.end is not None:
            if not window.start <= source_at <= created <= now < window.end:
                return SendResult(ok=False, detail="voice_window", declined=True)
            start, end = max(start, window.start), min(end, window.end)
        elif not source_at <= created <= now:
            return SendResult(ok=False, detail="voice_invalid_source_time", declined=True)

        # Keep the same daily counter across timed and continuous operation.
        daily_key = f"{self._quota_prefix}:{day_start.date()}:{chat_id}"
        legacy_key = f"{self._prefix}:chat:{chat_id}" if window.start is not None else daily_key
        key = legacy_key if window.test_chat_id else daily_key
        limit = 1 if window.test_chat_id else OWNER_DAILY_LIMIT if owner else DAILY_LIMIT
        reason = self._redis.eval(
            _RESERVE,
            2,
            key,
            legacy_key,
            int(start.timestamp()),
            int(end.timestamp()),
            limit,
            int(requested),
            int(reserve),
            int(day_start.timestamp()),
        )
        if reason == "ok":
            return None
        return SendResult(ok=False, detail=str(reason), declined=True)
