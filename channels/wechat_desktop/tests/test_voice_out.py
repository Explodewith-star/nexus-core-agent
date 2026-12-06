"""语音出站：WAV 闸门、通道路由、发送器的每一道否决。

这些用例**一律不碰微信、不碰声卡**：音频解析是纯函数，路由与发射器
用替身。真实设备验证在 ``scripts/probe_voice_out.py``，由人盯着跑。
"""

from __future__ import annotations

import base64
import json
import struct
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import numpy as np
import pytest

from nexus_channel_wechat import voice_out
from nexus_channel_wechat.audio_win import (
    AudioDevice,
    AudioDeviceError,
    LoopbackResult,
    _matches_playback,
)
from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.consumer import ResponseConsumer, _voice_hint
from nexus_channel_wechat.sender import SendResult
from nexus_channel_wechat.tts import SiliconFlowTts, TtsError, TtsResult
from nexus_channel_wechat.voice_out import VoiceSender
from nexus_channel_wechat.wav import WavError, check_speakable, parse_wav


def make_wav(seconds: float, *, rate: int = 24000, channels: int = 1) -> bytes:
    frames = int(rate * seconds)
    payload = b"\x01\x00" * frames * channels
    block = channels * 2
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * block, block, 16)
    return (
        b"RIFF"
        + struct.pack("<I", 36 + len(payload))
        + b"WAVE"
        + b"fmt "
        + struct.pack("<I", len(fmt))
        + fmt
        + b"data"
        + struct.pack("<I", len(payload))
        + payload
    )


def streaming_wav(seconds: float, *, rate: int = 24000) -> bytes:
    """硅基流动实际返回的形态：``data`` 长度是 0x7FFFFFC0 占位值。"""
    payload = b"\x00\x00" * int(rate * seconds)
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    return (
        b"RIFF"
        + struct.pack("<I", 0xFFFFFFFF)
        + b"WAVE"
        + b"fmt "
        + struct.pack("<I", len(fmt))
        + fmt
        + b"data"
        + struct.pack("<I", 0x7FFFFFC0)
        + payload
    )


# ------------------------------------------------------------------ WAV


def test_streaming_wav_uses_real_bytes_not_the_placeholder_size() -> None:
    info = parse_wav(streaming_wav(2.0))
    assert 1.9 < info.seconds < 2.1
    normal = info.to_wav()
    assert struct.unpack_from("<I", normal, 4)[0] == len(normal) - 8
    assert parse_wav(normal) == info


@pytest.mark.parametrize("use_reference", [False, True])
def test_tts_config_selects_one_voice_source(tmp_path: Path, use_reference: bool) -> None:
    reference = tmp_path / "whale.wav"
    env = {"NEXUS_CHANNEL_VOICE_TTS_VOICE": "speech:my-registered-voice:id"}
    if use_reference:
        reference.write_bytes(streaming_wav(2.0))
        reference.with_suffix(".txt").write_text("参考音逐字稿。", encoding="utf-8-sig")
        env["NEXUS_CHANNEL_VOICE_TTS_REFERENCE_WAV"] = str(reference)
    tts = SiliconFlowTts.from_config(ChannelConfig.from_env(env))
    try:
        response = httpx.Response(200, content=make_wav(1.0))
        with patch.object(httpx.Client, "post", return_value=response) as post:
            result = tts.synthesize("待合成的新句子。")
        payload = post.call_args.kwargs["json"]
        assert payload["input"] == "待合成的新句子。"
        if use_reference:
            assert "voice" not in payload
            (sample,) = payload["references"]
            assert sample["text"] == "参考音逐字稿。"
            kind, encoded = sample["audio"].split(",", 1)
            assert kind == "data:audio/wav;base64"
            wav = base64.b64decode(encoded)
            assert struct.unpack_from("<I", wav, 4)[0] == len(wav) - 8
            assert parse_wav(wav) == parse_wav(reference.read_bytes())
            assert result.voice == "whale"
        else:
            assert "references" not in payload
            assert payload["voice"] == result.voice == "speech:my-registered-voice:id"
    finally:
        tts.close()


@pytest.mark.parametrize("bad", ["missing_audio", "missing_text", "empty_text", "bad_wav", "long"])
def test_bad_reference_declines_before_network(tmp_path: Path, bad: str) -> None:
    reference = tmp_path / "sample.wav"
    if bad != "missing_audio":
        wave_bytes = make_wav(30 if bad == "long" else 1)
        reference.write_bytes(b"invalid" if bad == "bad_wav" else wave_bytes)
    if bad != "missing_text":
        reference.with_suffix(".txt").write_text(
            " " if bad == "empty_text" else "参考", encoding="utf-8"
        )
    tts = SiliconFlowTts("test", reference_wav=reference)
    try:
        with patch.object(httpx.Client, "post") as post, pytest.raises(TtsError) as exc:
            tts.synthesize("你好")
        assert exc.value.code == "tts_reference_invalid"
        post.assert_not_called()
    finally:
        tts.close()


def test_non_pcm_wav_is_rejected() -> None:
    data = bytearray(make_wav(1.0))
    # wFormatTag 改成 3（IEEE float）
    data[20:22] = struct.pack("<H", 3)
    with pytest.raises(WavError) as exc:
        parse_wav(bytes(data))
    assert exc.value.code == "wav_not_pcm"


def test_garbage_is_rejected() -> None:
    with pytest.raises(WavError):
        parse_wav(b"not a wav at all")


def test_speakable_window() -> None:
    check_speakable(parse_wav(make_wav(2.0)), min_seconds=0.8, max_seconds=20)
    with pytest.raises(WavError) as short:
        check_speakable(parse_wav(make_wav(0.2)), min_seconds=0.8, max_seconds=20)
    assert short.value.code == "wav_too_short"
    with pytest.raises(WavError) as long:
        check_speakable(parse_wav(make_wav(25)), min_seconds=0.8, max_seconds=20)
    assert long.value.code == "wav_too_long"


# ------------------------------------------------------------------ 平台标记


def test_voice_requested_only_for_explicit_mode() -> None:
    assert _voice_hint({"ext": {"voice": {"mode": "voice"}}}) == {"mode": "voice"}
    assert _voice_hint({"ext": {"voice": {"mode": "text"}}}) is None
    assert _voice_hint({"ext": {}}) is None
    assert _voice_hint({}) is None


# ------------------------------------------------------------------ 通道路由


class FakeRedis:
    def __init__(self) -> None:
        self.acked: list[str] = []
        self.kv: dict[str, str] = {}

    def exists(self, key: str) -> int:
        return 1 if key in self.kv else 0

    def get(self, key: str) -> str | None:
        return self.kv.get(key)

    def set(self, key: str, value: str, ex: int | None = None, *, nx: bool = False) -> bool:
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    def delete(self, key: str) -> None:
        self.kv.pop(key, None)

    def xack(self, stream: str, group: str, entry_id: str) -> int:
        self.acked.append(entry_id)
        return 1


class FakeGuard:
    def allow(self, conversation_id: str) -> bool:
        return True

    def record(self, conversation_id: str) -> None:
        return None


class TextOnlySender:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def send_text(
        self,
        conversation_id: str,
        text: str,
        *,
        mention_channel_user_ids: tuple[str, ...] = (),
    ) -> SendResult:
        self.calls.append((conversation_id, text))
        return SendResult(ok=True, detail="ok")

    def send_sticker(self, conversation_id: str, md5: str) -> SendResult:
        raise AssertionError("不该发表情")

    def send_quote(self, conversation_id: str, text: str, target_text: str) -> SendResult:
        raise AssertionError("不该引用")

    def favorite_sticker(self, conversation_id: str, md5: str) -> SendResult:
        raise AssertionError("不该收藏")

    def quote_target(self, message_id: str) -> str:
        return ""


def _payload(text: str, *, voice: bool = True) -> dict[str, Any]:
    body: dict[str, Any] = {
        "response_id": "resp-voice",
        "idempotency_key": "resp:chat-1:resp-voice",
        "created_at": "2026-11-23T12:00:00Z",
        "scope": {"tenant_id": "t1"},
        "channel": {"channel_type": "wechat_desktop", "channel_instance_id": "wx-test"},
        "conversation_id": "chat-1",
        "action": "reply",
        "reply_to": {"message_id": "source-1", "quote": False},
        "content_parts": [{"type": "text", "text": text}],
        "delivery": {"mode": "immediate", "expires_at": None, "defer_reason": None},
    }
    if voice:
        body["ext"] = {"voice": {"mode": "voice"}}
    return body


def _consumer(
    sender: TextOnlySender, voice: Any = None, *, pilot: Any = None
) -> tuple[ResponseConsumer, FakeRedis]:
    redis_client = FakeRedis()
    consumer = ResponseConsumer(
        redis_client,  # type: ignore[arg-type]
        sender,
        stream="s",
        group="g",
        consumer_name="c1",
        channel_instance_id="wx-test",
        rate_guard=FakeGuard(),  # type: ignore[arg-type]
        voice_sender=voice,
        voice_pilot_sender=pilot,
    )
    return consumer, redis_client


def test_voice_success_suppresses_the_text() -> None:
    sender = TextOnlySender()
    calls: list[tuple[str, str]] = []

    def _voice(conversation_id: str, text: str) -> SendResult:
        calls.append((conversation_id, text))
        return SendResult(ok=True, detail="voice 2.0s")

    consumer, redis_client = _consumer(sender, _voice)
    stats = consumer._process(
        "1-0", {"type": "response.ready", "payload": json.dumps(_payload("晚上吃啥"))}
    )

    assert calls == [("chat-1", "晚上吃啥")]
    assert sender.calls == []
    assert stats.sent == 1
    assert redis_client.acked == ["1-0"]


def test_voice_declined_falls_back_to_text() -> None:
    sender = TextOnlySender()
    consumer, _ = _consumer(
        sender, lambda c, t: SendResult(ok=False, detail="voice_button_not_found", declined=True)
    )
    stats = consumer._process(
        "2-0",
        {"type": "response.ready", "payload": json.dumps(_payload("晚上吃啥"))},
    )

    assert sender.calls == [("chat-1", "晚上吃啥")]
    assert stats.sent == 1


def test_unconfirmed_voice_is_acked_and_never_resent_as_text() -> None:
    sender = TextOnlySender()
    consumer, redis_client = _consumer(
        sender, lambda c, t: SendResult(ok=False, detail="voice_unconfirmed", retryable=False)
    )
    stats = consumer._process(
        "3-0",
        {"type": "response.ready", "payload": json.dumps(_payload("晚上吃啥"))},
    )

    assert sender.calls == []
    assert stats.failed == 1
    assert redis_client.acked == ["3-0"]


def test_voice_skipped_defers_without_text() -> None:
    sender = TextOnlySender()
    consumer, redis_client = _consumer(
        sender, lambda c, t: SendResult(ok=False, detail="全屏", skipped=True)
    )
    stats = consumer._process(
        "4-0",
        {"type": "response.ready", "payload": json.dumps(_payload("晚上吃啥"))},
    )

    assert sender.calls == []
    assert stats.deferred == 1
    assert redis_client.acked == []


@pytest.mark.parametrize("declined", [False, True])
def test_explicit_group_voice_keeps_quote_as_text_fallback(
    declined: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    group = "test@chatroom"
    voice_calls: list[str] = []
    quotes: list[tuple[str, str, str]] = []

    def pilot(chat: str, text: str, payload: dict[str, Any]) -> SendResult:
        assert chat == group
        voice_calls.append(text)
        return SendResult(ok=not declined, declined=declined)

    def quote(chat: str, text: str, source: str) -> SendResult:
        quotes.append((chat, text, source))
        return SendResult(ok=True)

    sender = TextOnlySender()
    monkeypatch.setattr(sender, "send_quote", quote)
    consumer, _ = _consumer(sender, pilot=pilot)
    body = _payload("我今天准备吃火锅")
    body["conversation_id"] = group
    body["reply_to"]["quote"] = True
    body["ext"]["quote_target_text"] = "晚上吃什么"
    body["ext"]["voice"].update(conversation_kind="group", requested="true")
    event = {"type": "response.ready", "payload": json.dumps(body)}
    assert consumer._process("5-0", event).sent == 1
    consumer._process("6-0", event)
    assert voice_calls == ["我今天准备吃火锅"]
    assert quotes == ([(group, "我今天准备吃火锅", "晚上吃什么")] if declined else [])
    assert sender.calls == []


@pytest.mark.parametrize(
    ("mentioned", "declined", "expected_voice", "expected_text"),
    [
        ("requester", False, True, False),
        ("requester", True, True, True),
        ("someone-else", False, False, True),
    ],
)
def test_explicit_group_voice_can_answer_requester_without_losing_text_mention(
    mentioned: str, declined: bool, expected_voice: bool, expected_text: bool
) -> None:
    group = "test@chatroom"
    voice_calls: list[str] = []
    text_mentions: list[tuple[str, ...]] = []

    def pilot(chat: str, text: str, payload: dict[str, Any]) -> SendResult:
        voice_calls.append(chat)
        return SendResult(ok=not declined, declined=declined)

    class MentionSender(TextOnlySender):
        def send_text(
            self,
            conversation_id: str,
            text: str,
            *,
            mention_channel_user_ids: tuple[str, ...] = (),
        ) -> SendResult:
            text_mentions.append(mention_channel_user_ids)
            return super().send_text(
                conversation_id, text, mention_channel_user_ids=mention_channel_user_ids
            )

    sender = MentionSender()
    consumer, _ = _consumer(sender, pilot=pilot)
    body = _payload("我今天准备吃火锅")
    body["conversation_id"] = group
    body["mentions"] = [{"channel_user_id": mentioned}]
    body["ext"]["voice"].update(
        conversation_kind="group", requested="true", requester_id="requester"
    )
    event = {"type": "response.ready", "payload": json.dumps(body)}
    assert consumer._process("7-0", event).sent == 1
    assert voice_calls == ([group] if expected_voice else [])
    assert text_mentions == ([(mentioned,)] if expected_text else [])


# ------------------------------------------------------------------ 发送器闸门


class FakeDb:
    wxid = "wxid_sender"

    def chat_ids_for_display_name(self, name: str) -> list[str]:
        return ["filehelper"] if name == "文件传输助手" else [name]

    def __init__(self, *, new_rows: list[dict[str, Any]] | None = None) -> None:
        self.new_rows = new_rows or []
        self.watermark_calls = 0

    def get_messages(self, conversation_id: str, limit: int = 1) -> list[dict[str, Any]]:
        self.watermark_calls += 1
        return [{"sort_seq": 100}]

    def get_new_messages(
        self, conversation_id: str, since_seq: int = 0, limit: int = 200
    ) -> list[dict[str, Any]]:
        return self.new_rows


class FakeGui:
    pid = 123
    main_hwnd = 42


class FakeUia:
    def __init__(self, rect: tuple[int, int, int, int] | None) -> None:
        self.rect = rect
        self.actions: list[str] = []
        self.recording = False

    def click_voice_control(self, action: str, expected_chat: str) -> bool:
        if expected_chat != self.current_chat() or (action != "open") != self.recording:
            return False
        self.actions.append(action)
        self.recording = action == "open"
        return True

    def voice_control(self, action: str) -> object | None:
        return object() if self.recording else None

    def ensure_window(self, wake: bool = True) -> bool:
        return True

    def current_chat(self) -> str:
        return "文件传输助手"

    def voice_button_rect(self) -> tuple[int, int, int, int] | None:
        return self.rect


class FakeSender:
    def __init__(self, *, rect: tuple[int, int, int, int] | None = (10, 20, 30, 40)) -> None:
        self.gui = FakeGui()
        self.ui_lock = threading.RLock()
        self.db = FakeDb()
        self._uia = FakeUia(rect)
        self.restored = 0

    def resolve_display_name(self, chat_id: str) -> str:
        return "文件传输助手" if chat_id == "filehelper" else chat_id

    def ensure_target(self, display_name: str) -> tuple[bool, str]:
        return True, display_name

    def uia(self) -> FakeUia:
        return self._uia

    def restore_foreground(self) -> None:
        self.restored += 1


class FakeTts:
    def synthesize(self, text: str) -> TtsResult:
        return TtsResult(wav=make_wav(2.0), model="m", voice="v")


def _config(**overrides: Any) -> ChannelConfig:
    base: dict[str, Any] = {
        "voice_send_enabled": True,
        "voice_send_dry_run": False,
        "voice_tts_api_key": "k",
        "skip_when_fullscreen": False,
    }
    base.update(overrides)
    return ChannelConfig(**base)


@pytest.fixture(autouse=True)
def _devices(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_out, "foreground_window", lambda: (42, "weixin.exe", ""))
    capture_states = iter([False, True])
    monkeypatch.setattr(voice_out, "cable_capture_active", lambda *a: next(capture_states, True))
    monkeypatch.setattr(
        voice_out,
        "list_output_devices",
        lambda: (AudioDevice(index=3, name="CABLE Input (VB-Audio Virtual"),),
    )
    monkeypatch.setattr(
        voice_out,
        "list_input_devices",
        lambda: (AudioDevice(index=1, name="CABLE Output (VB-Audio Virtual"),),
    )
    monkeypatch.setattr(
        voice_out,
        "check_cable_route",
        lambda *a, **k: LoopbackResult(ok=True, reason="ok", rms=0.2),
    )
    monkeypatch.setattr(voice_out, "play_pcm", lambda *a, **k: 2.0)


def test_sender_disabled_declines() -> None:
    sender = VoiceSender(_config(voice_send_enabled=False), FakeSender())
    assert sender.send("filehelper", "你好").detail == "voice_send_disabled"


def test_sender_without_tts_declines() -> None:
    sender = VoiceSender(_config(), FakeSender())
    assert sender.send("filehelper", "你好").detail == "voice_tts_unavailable"


def test_sender_dry_run_never_presses(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeSender()
    sender = VoiceSender(_config(voice_send_dry_run=True), fake, tts=FakeTts())
    result = sender.send("filehelper", "你好")
    assert result.detail == "voice_dry_run"
    assert fake.uia().actions == []


def test_sender_declines_when_loopback_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        voice_out,
        "check_cable_route",
        lambda *a, **k: LoopbackResult(ok=False, reason="default_mic_silent", rms=0.0001),
    )
    fake = FakeSender()
    sender = VoiceSender(_config(), fake, tts=FakeTts())
    result = sender.send("filehelper", "你好")
    assert result.detail == "voice_loopback_default_mic_silent"
    assert fake.uia().actions == []


def test_sender_declines_without_voice_button() -> None:
    fake = FakeSender(rect=None)
    sender = VoiceSender(_config(), fake, tts=FakeTts())
    result = sender.send("filehelper", "你好")
    assert result.detail == "voice_button_not_found"
    assert fake.uia().actions == []


def test_sender_confirms_by_new_voice_row() -> None:
    fake = FakeSender()
    fake.db.new_rows = [_voice_row()]
    sender = VoiceSender(_config(), fake, tts=FakeTts())
    result = sender.send("filehelper", "你好")
    assert result.ok and result.confirmed
    assert fake.uia().actions == ["open", "send"]
    assert fake.restored == 1


def test_sender_confirms_group_voice_without_counting_member_voice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeSender()
    group = "test@chatroom"
    title = "群聊测试"
    monkeypatch.setattr(fake, "resolve_display_name", lambda chat: title if chat == group else "")
    monkeypatch.setattr(fake.db, "chat_ids_for_display_name", lambda name: [group])
    monkeypatch.setattr(fake.uia(), "current_chat", lambda: title)
    fake.db.new_rows = [_voice_row(sender_username="member"), _voice_row(sort_seq=102)]
    sender = VoiceSender(_config(), fake, tts=FakeTts())
    assert sender.send(group, "你好").confirmed
    assert fake.uia().actions == ["open", "send"]


def test_sender_without_confirmation_is_not_retryable() -> None:
    fake = FakeSender()
    fake.db.new_rows = [{"type": "文本", "sort_seq": 101}]
    sender = VoiceSender(
        _config(voice_verify_timeout=0.05), fake, tts=FakeTts(), sleep=lambda _s: None
    )
    result = sender.send("filehelper", "你好")
    assert result.ok is False
    assert result.retryable is False
    assert result.detail == "voice_unconfirmed"


def _voice_row(**overrides: Any) -> dict[str, Any]:
    return {
        "type": "语音",
        "sort_seq": 101,
        "sender_username": FakeDb.wxid,
        "create_time": int(time.time()),
        "content": '<msg><voicemsg voicelength="2100"/></msg>',
        **overrides,
    }


@pytest.mark.parametrize(
    "rows",
    [
        [{"sender_username": "peer"}],
        [{"sort_seq": 99}],
        [{"create_time": 1}],
        [{"content": "[语音]"}],
        [{"content": '<msg><voicemsg voicelength="20000"/></msg>'}],
        [{}, {"sort_seq": 102}],
    ],
)
def test_unrelated_or_ambiguous_voice_stays_unknown(rows: list[dict[str, Any]]) -> None:
    fake = FakeSender()
    fake.db.new_rows = [_voice_row(**r) for r in rows]
    sender = VoiceSender(
        _config(voice_verify_timeout=0.01), fake, tts=FakeTts(), sleep=lambda _: None
    )
    result = sender.send("filehelper", "你好")
    assert not result.ok and not result.retryable and result.detail == "voice_unconfirmed"


@pytest.mark.parametrize("status", [401, 503])
def test_tts_failure_falls_back_once(status: int) -> None:
    class FailedTts:
        def synthesize(self, text: str) -> TtsResult:
            raise TtsError(f"tts_http_{status}", retryable=status == 503)

    fake = FakeSender()
    text_sender = TextOnlySender()
    consumer, _ = _consumer(text_sender, VoiceSender(_config(), fake, tts=FailedTts()).send)
    assert (
        consumer._process(
            "5-0", {"type": "response.ready", "payload": json.dumps(_payload("你好"))}
        ).sent
        == 1
    )
    assert text_sender.calls == [("chat-1", "你好")]
    assert fake.uia().actions == []


def test_loud_unrelated_audio_cannot_pass_loopback() -> None:
    rng = np.random.default_rng(42)
    signal = rng.integers(-8000, 8000, 4000, dtype=np.int16)
    delayed = np.pad(signal // 2, (250, 30))
    unrelated = rng.integers(-8000, 8000, 4500, dtype=np.int16)
    assert _matches_playback(signal.tobytes(), delayed.tobytes(), 1)
    assert not _matches_playback(signal.tobytes(), unrelated.tobytes(), 1)


def test_dry_run_checks_identity_and_target_button(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeSender(rect=None)
    sender = VoiceSender(_config(voice_send_dry_run=True), fake, tts=FakeTts())
    assert sender.send("filehelper", "你好").detail == "voice_button_not_found"
    monkeypatch.setattr(fake.db, "chat_ids_for_display_name", lambda _: ["filehelper", "other"])
    assert sender.send("filehelper", "你好").skipped
    assert not fake.uia().actions


def test_missing_db_or_watermark_cannot_press(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeSender()
    sender = VoiceSender(_config(), fake, tts=FakeTts())
    monkeypatch.setattr(fake.db, "get_messages", lambda *args, **kwargs: [])
    assert sender.send("filehelper", "你好").detail == "voice_watermark_unavailable"
    monkeypatch.setattr(fake, "db", None)
    assert sender.send("filehelper", "你好").skipped
    assert not fake.uia().actions


def test_playback_failure_cancels_draft_and_allows_text(monkeypatch: pytest.MonkeyPatch) -> None:
    def failed(*args: Any, **kwargs: Any) -> float:
        raise AudioDeviceError("wave_out_timeout")

    monkeypatch.setattr(voice_out, "play_pcm", failed)
    fake = FakeSender()
    sender = VoiceSender(_config(), fake, tts=FakeTts(), sleep=lambda _: None)
    result = sender.send("filehelper", "你好")
    assert result.declined and fake.uia().actions == ["open", "cancel"]


def test_post_submit_exception_never_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeSender()
    click = fake.uia().click_voice_control

    def interrupted(action: str, chat: str) -> bool:
        clicked = click(action, chat)
        if action == "send":
            raise OSError("UI interrupted after click")
        return clicked

    monkeypatch.setattr(fake.uia(), "click_voice_control", interrupted)
    sender = VoiceSender(_config(), fake, tts=FakeTts(), sleep=lambda _: None)
    result = sender.send("filehelper", "你好")
    assert not result.ok and not result.retryable and not result.declined
    assert fake.uia().actions == ["open", "send"]


def test_confirmation_accepts_wechat_creation_two_seconds_after_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeSender()
    fake.db.new_rows = [
        _voice_row(create_time=1006, content='<msg><voicemsg voicelength="3800"/></msg>')
    ]
    monkeypatch.setattr(time, "time", lambda: 1006.5)
    sender = VoiceSender(_config(), fake)
    assert sender._confirm("peer", 100, FakeDb.wxid, 1000, 1004, 2.76) == fake.db.new_rows[0]
