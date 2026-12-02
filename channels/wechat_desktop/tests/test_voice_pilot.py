from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from redis import Redis, RedisError

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.policy import ChatAccessPolicy
from nexus_channel_wechat.sender import SendResult
from nexus_channel_wechat.voice_pilot import PilotWindow, VoicePilot


def test_window_rejects_naive_time(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="explicit offset"):
        PilotWindow.from_env(
            {
                "NEXUS_CHANNEL_VOICE_PILOT_START": "2026-12-03T09:00:00",
                "NEXUS_CHANNEL_VOICE_PILOT_END": "2026-12-03T22:00:00+08:00",
                "NEXUS_CHANNEL_VOICE_PILOT_STOP_FILE": str(tmp_path / "stop"),
            }
        )


@pytest.fixture
def pilot(tmp_path: Path) -> tuple[VoicePilot, Mock, Mock, PilotWindow, datetime]:
    url = os.environ.get("NEXUS_CHANNEL_TEST_REDIS_URL", "redis://127.0.0.1:6380/0")
    with Redis.from_url(url, socket_connect_timeout=0.25, socket_timeout=0.25) as redis:
        try:
            redis.ping()
        except RedisError:
            pytest.skip("isolated Redis is required for the voice quota")
    now = datetime.now(UTC) - timedelta(seconds=1)
    window = PilotWindow(
        now - timedelta(seconds=5), now + timedelta(minutes=10), tmp_path / "stop", ""
    )
    config = ChannelConfig(
        redis_url=url,
        internal_api_token="x" * 32,
        tenant_id=uuid4().hex,
        owner_channel_user_id="owner",
        voice_owner_unlimited=True,
    )
    voice = Mock()
    result = VoicePilot(config, window, voice)

    def send(chat_id: str, text: str, *, before_submit: Mock) -> SendResult:
        return before_submit() or SendResult(ok=True, confirmed=True, detail="voice")

    voice.send.side_effect = send
    policy = Mock()
    policy.fetch_policy.return_value = (
        ChatAccessPolicy(
            frozenset({"alice", "owner", "group@chatroom"}), frozenset(), False, "owner"
        ),
        "version-1",
    )
    result._policy = policy
    result.prime()
    return result, voice, policy, window, now


def payload(
    created: datetime, *, requested: bool = False, owner_request: bool = False
) -> dict[str, object]:
    return {
        "created_at": created.isoformat(),
        "ext": {
            "voice": {
                "requested": str(requested).lower(),
                "conversation_kind": "direct",
                "source_at": created.isoformat(),
                "owner_request": str(owner_request).lower(),
            }
        },
    }


TEXT = "在呢，你慢慢说吧。"


def test_reserves_only_three_submissions_and_honors_cooldown(
    pilot: tuple[VoicePilot, Mock, Mock, PilotWindow, datetime],
) -> None:
    send, voice, _, window, now = pilot
    assert send.send_response("alice", TEXT, payload(now)).ok
    assert send.send_response("alice", TEXT, payload(now)).detail == "voice_interval"
    assert send.send_response("alice", TEXT, payload(now, requested=True)).ok
    assert send.send_response("alice", TEXT, payload(now, requested=True)).ok
    assert (
        send.send_response("alice", TEXT, payload(now, requested=True)).detail
        == "voice_daily_limit"
    )
    assert voice.send.call_count == 3
    assert send.send_response("alice", TEXT, payload(window.start - timedelta(seconds=1))).declined
    assert send.send_response("group@chatroom", TEXT, payload(now)).declined


def test_snapshot_excludes_new_chat_and_checks_revocation_before_click(
    pilot: tuple[VoicePilot, Mock, Mock, PilotWindow, datetime],
) -> None:
    send, _, policy, window, now = pilot
    allowed = ChatAccessPolicy(frozenset({"alice", "bob"}), frozenset(), False)
    revoked = ChatAccessPolicy(frozenset({"bob"}), frozenset(), False)
    policy.fetch_policy.return_value = (allowed, "version-2")
    assert send.send_response("bob", TEXT, payload(now)).detail == "voice_chat_outside_pilot"
    policy.fetch_policy.side_effect = [(allowed, "version-2"), (revoked, "version-3")]
    result = send.send_response("alice", TEXT, payload(now))
    assert result.detail == "voice_access_revoked"
    assert not result.retryable
    window.stop_file.touch()
    assert send.send_response("alice", TEXT, payload(now)).detail == "voice_pilot_paused"


def test_owner_can_repeat_explicit_requests_without_opening_another_chat(
    pilot: tuple[VoicePilot, Mock, Mock, PilotWindow, datetime],
) -> None:
    send, _, policy, window, _ = pilot
    source = window.start - timedelta(seconds=1)
    owner_hint = payload(source, requested=True, owner_request=True)
    assert all(send.send_response("owner", TEXT, owner_hint).ok for _ in range(5))
    assert send.send_response("alice", TEXT, owner_hint).detail == "voice_window"
    policy.fetch_policy.return_value = (
        ChatAccessPolicy(frozenset({"owner"}), frozenset({"owner"}), False, "owner"),
        "version-2",
    )
    result = send.send_response("owner", TEXT, owner_hint)
    assert result.detail == "voice_access_revoked" and not result.retryable
