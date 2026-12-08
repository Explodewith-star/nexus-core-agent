from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest
from redis import Redis, RedisError

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.policy import ChatAccessPolicy
from nexus_channel_wechat.sender import SendResult
from nexus_channel_wechat.voice_pilot import BEIJING, PilotWindow, VoicePilot


def test_window_rejects_naive_time(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="explicit offset"):
        PilotWindow.from_env(
            {
                "NEXUS_CHANNEL_VOICE_PILOT_START": "2026-12-03T09:00:00",
                "NEXUS_CHANNEL_VOICE_PILOT_END": "2026-12-03T22:00:00+08:00",
                "NEXUS_CHANNEL_VOICE_PILOT_STOP_FILE": str(tmp_path / "stop"),
            }
        )


def test_continuous_mode_requires_explicit_opt_in_and_stop_file(tmp_path: Path) -> None:
    env = {"NEXUS_CHANNEL_VOICE_PILOT_STOP_FILE": str(tmp_path / "stop")}
    assert PilotWindow.from_env(env) is None
    env["NEXUS_CHANNEL_VOICE_CONTINUOUS_ENABLED"] = "true"
    assert PilotWindow.from_env(env) == PilotWindow(None, None, tmp_path / "stop", "")
    with pytest.raises(ValueError, match="empty pilot dates"):
        PilotWindow.from_env({**env, "NEXUS_CHANNEL_VOICE_PILOT_END": "2026-12-09T23:59:00+08:00"})
    with pytest.raises(ValueError, match="empty pilot dates"):
        PilotWindow.from_env({**env, "NEXUS_CHANNEL_VOICE_TEST_CHAT_ID": "alice"})
    with pytest.raises(ValueError, match="absolute stop-file"):
        PilotWindow.from_env({**env, "NEXUS_CHANNEL_VOICE_PILOT_STOP_FILE": ""})


@pytest.fixture
def pilot(tmp_path: Path) -> tuple[VoicePilot, Mock, Mock, ChannelConfig, PilotWindow, datetime]:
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

    def send(chat_id: str, text: str, *, before_submit: Mock, stage: Mock) -> SendResult:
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
    return result, voice, policy, config, window, now


def payload(
    created: datetime, *, requested: bool = False, owner_request: bool = False, kind: str = "direct"
) -> dict[str, object]:
    return {
        "created_at": created.isoformat(),
        "ext": {
            "voice": {
                "requested": str(requested).lower(),
                "conversation_kind": kind,
                "source_at": created.isoformat(),
                "owner_request": str(owner_request).lower(),
            }
        },
    }


TEXT = "在呢，你慢慢说吧。"


@pytest.mark.parametrize(("chat_id", "kind"), [("alice", "direct"), ("group@chatroom", "group")])
def test_whitelisted_chat_has_ten_submissions_and_keeps_cooldown(
    pilot: tuple[VoicePilot, Mock, Mock, ChannelConfig, PilotWindow, datetime],
    chat_id: str,
    kind: str,
) -> None:
    send, voice, _, _, window, now = pilot
    assert send.send_response(chat_id, TEXT, payload(now, kind=kind)).ok
    assert send.send_response(chat_id, TEXT, payload(now, kind=kind)).detail == "voice_interval"
    explicit = payload(now, requested=True, kind=kind, owner_request=True)
    assert all(send.send_response(chat_id, TEXT, explicit).ok for _ in range(9))
    assert send.send_response(chat_id, TEXT, explicit).detail == "voice_daily_limit"
    assert voice.send.call_count == 10
    assert window.start is not None
    before_window = payload(window.start - timedelta(seconds=1), kind=kind)
    assert send.send_response(chat_id, TEXT, before_window).declined


def test_live_allowlist_admits_new_chat_and_checks_revocation_before_click(
    pilot: tuple[VoicePilot, Mock, Mock, ChannelConfig, PilotWindow, datetime],
) -> None:
    send, _, policy, _, window, now = pilot
    group_hint = payload(now, kind="group")
    group = "new@chatroom"
    assert send.send_response(group, TEXT, group_hint).detail == "voice_access_revoked"
    allowed = ChatAccessPolicy(frozenset({"alice", group}), frozenset(), False)
    revoked = ChatAccessPolicy(frozenset({"alice"}), frozenset(), False)
    policy.fetch_policy.return_value = (allowed, "version-2")
    assert send.send_response(group, TEXT, group_hint).ok
    assert send.send_response(group, TEXT, payload(now)).detail == "voice_ineligible_reply"
    policy.fetch_policy.side_effect = [(allowed, "version-2"), (revoked, "version-3")]
    result = send.send_response(group, TEXT, payload(now, kind="group", requested=True))
    assert result.detail == "voice_access_revoked"
    assert not result.retryable
    window.stop_file.touch()
    assert send.send_response("alice", TEXT, payload(now)).detail == "voice_pilot_paused"


def test_owner_shares_a_hundred_submissions_across_rollout_and_restart(
    pilot: tuple[VoicePilot, Mock, Mock, ChannelConfig, PilotWindow, datetime],
) -> None:
    send, voice, policy, config, window, now = pilot
    restart = VoicePilot(replace(config, voice_owner_unlimited=False), window, voice)
    restart._policy = policy
    assert restart.send_response("owner", TEXT, payload(now, requested=True)).ok
    assert window.start is not None
    source = window.start - timedelta(seconds=1)
    owner_hint = payload(source, requested=True, owner_request=True)
    assert all(send.send_response("owner", TEXT, owner_hint).ok for _ in range(99))
    assert send.send_response("owner", TEXT, owner_hint).detail == "voice_daily_limit"
    new_window = replace(window, start=window.start - timedelta(seconds=2))
    restart = VoicePilot(config, new_window, voice)
    restart._policy = policy
    assert restart.send_response("owner", TEXT, owner_hint).detail == "voice_daily_limit"
    assert send.send_response("alice", TEXT, owner_hint).detail == "voice_window"
    assert send.send_response("alice", TEXT, payload(now, requested=True)).ok
    policy.fetch_policy.return_value = (
        ChatAccessPolicy(frozenset({"owner"}), frozenset({"owner"}), False, "owner"),
        "version-2",
    )
    result = send.send_response("owner", TEXT, owner_hint)
    assert result.detail == "voice_access_revoked" and not result.retryable


@pytest.mark.parametrize(("chat_id", "kind"), [("alice", "direct"), ("group@chatroom", "group")])
def test_continuous_voice_uses_existing_daily_quota_and_stop_file(
    pilot: tuple[VoicePilot, Mock, Mock, ChannelConfig, PilotWindow, datetime],
    chat_id: str,
    kind: str,
) -> None:
    timed, voice, policy, config, window, now = pilot
    assert window.start is not None
    before_window = payload(window.start - timedelta(seconds=1), requested=True, kind=kind)
    assert timed.send_response(chat_id, TEXT, before_window).detail == "voice_window"
    assert timed.send_response(chat_id, TEXT, payload(now, kind=kind)).ok

    continuous = VoicePilot(config, replace(window, start=None, end=None), voice)
    continuous._policy = policy
    assert (
        continuous.send_response(chat_id, TEXT, payload(now, kind=kind)).detail == "voice_interval"
    )
    assert all(continuous.send_response(chat_id, TEXT, before_window).ok for _ in range(9))
    assert continuous.send_response(chat_id, TEXT, before_window).detail == "voice_daily_limit"
    assert voice.send.call_count == 10
    window.stop_file.touch()
    assert continuous.send_response(chat_id, TEXT, before_window).detail == "voice_pilot_paused"


def test_continuous_voice_pauses_after_two_unconfirmed_submissions(
    pilot: tuple[VoicePilot, Mock, Mock, ChannelConfig, PilotWindow, datetime],
) -> None:
    _, voice, policy, config, window, now = pilot
    continuous = VoicePilot(config, replace(window, start=None, end=None), voice)
    continuous._policy = policy
    voice.send.side_effect = None
    voice.send.return_value = SendResult(ok=False, detail="voice_unconfirmed", retryable=False)
    hint = payload(now, requested=True)
    for _ in range(2):
        assert continuous.send_response("alice", TEXT, hint).detail == "voice_unconfirmed"
    assert continuous.send_response("alice", TEXT, hint).detail == "voice_pilot_paused"


def test_regular_quota_preserves_prior_version_usage_and_is_daily(
    pilot: tuple[VoicePilot, Mock, Mock, ChannelConfig, PilotWindow, datetime],
) -> None:
    send, _, _, _, _, now = pilot
    legacy = f"{send._prefix}:chat:alice"
    send._redis.hset(legacy, mapping={"count": 3, "last": int(now.timestamp())})
    send._redis.expire(legacy, 10)
    explicit = payload(now, requested=True)
    assert all(send.send_response("alice", TEXT, explicit).ok for _ in range(7))
    assert send.send_response("alice", TEXT, explicit).detail == "voice_daily_limit"
    day = datetime.now(BEIJING).date()
    assert send._redis.hget(f"{send._quota_prefix}:{day}:alice", "count") == "10"


def test_canary_limit_stays_one_even_for_owner(
    pilot: tuple[VoicePilot, Mock, Mock, ChannelConfig, PilotWindow, datetime],
) -> None:
    _, voice, policy, config, window, now = pilot
    send = VoicePilot(config, replace(window, test_chat_id="owner"), voice)
    send._policy = policy
    explicit = payload(now, requested=True, owner_request=True)
    assert send.send_response("owner", TEXT, explicit).ok
    assert send.send_response("owner", TEXT, explicit).detail == "voice_daily_limit"
    assert send.send_response("alice", TEXT, explicit).detail == "voice_chat_outside_pilot"


def test_two_group_replies_compete_for_the_last_daily_submission(
    pilot: tuple[VoicePilot, Mock, Mock, ChannelConfig, PilotWindow, datetime],
) -> None:
    pilot_sender, voice, _, _, _, now = pilot
    group = "group@chatroom"
    hint = payload(now, requested=True, owner_request=True, kind="group")
    for _ in range(9):
        assert pilot_sender.send_response(group, TEXT, hint).confirmed
    both_synthesized = Barrier(2)

    def submit(chat_id: str, text: str, *, before_submit: Mock, stage: Mock) -> SendResult:
        both_synthesized.wait(timeout=5)
        return before_submit() or SendResult(ok=True, confirmed=True, detail="voice")

    voice.send.side_effect = submit
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(pilot_sender.send_response, group, TEXT, hint) for _ in range(2)]
        assert sorted(call.result().detail for call in attempts) == ["voice", "voice_daily_limit"]
