"""语音出站：WAV 闸门、通道路由、发送器的每一道否决。

这些用例**一律不碰微信、不碰声卡**：音频解析是纯函数，路由与发射器
用替身。真实设备验证在 ``scripts/probe_voice_out.py``，由人盯着跑。
"""

from __future__ import annotations

import struct
from typing import Any

import pytest

from nexus_channel_wechat import voice_out
from nexus_channel_wechat.audio_win import AudioDevice, LoopbackResult
from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.consumer import ResponseConsumer, _voice_requested
from nexus_channel_wechat.sender import SendResult
from nexus_channel_wechat.tts import TtsResult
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
    assert _voice_requested({"ext": {"voice": {"mode": "voice"}}}) is True
    assert _voice_requested({"ext": {"voice": {"mode": "text"}}}) is False
    assert _voice_requested({"ext": {}}) is False
    assert _voice_requested({}) is False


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


def _consumer(sender: TextOnlySender, voice: Any) -> tuple[ResponseConsumer, FakeRedis]:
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
        "1-0", {"type": "response.ready", "payload": __import__("json").dumps(_payload("晚上吃啥"))}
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
        {"type": "response.ready", "payload": __import__("json").dumps(_payload("晚上吃啥"))},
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
        {"type": "response.ready", "payload": __import__("json").dumps(_payload("晚上吃啥"))},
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
        {"type": "response.ready", "payload": __import__("json").dumps(_payload("晚上吃啥"))},
    )

    assert sender.calls == []
    assert stats.deferred == 1
    assert redis_client.acked == []


# ------------------------------------------------------------------ 发送器闸门


class FakeDb:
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
    def __init__(self, *, pressed: bool = True) -> None:
        self.pressed = pressed
        self.holds: list[tuple[int, int]] = []

    def wx_press_hold(
        self,
        x: int,
        y: int,
        during: Any = None,
        min_seconds: float = 0.8,
        max_seconds: float = 30.0,
    ) -> bool:
        self.holds.append((x, y))
        if during is not None:
            during()
        return self.pressed


class FakeUia:
    def __init__(self, rect: tuple[int, int, int, int] | None) -> None:
        self.rect = rect

    def ensure_window(self, wake: bool = True) -> bool:
        return True

    def voice_button_rect(self) -> tuple[int, int, int, int] | None:
        return self.rect


class FakeSender:
    def __init__(self, *, rect: tuple[int, int, int, int] | None = (10, 20, 30, 40)) -> None:
        self.gui = FakeGui()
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
        voice_out, "loopback_check", lambda *a, **k: LoopbackResult(ok=True, reason="ok", rms=0.2)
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
    assert fake.gui.holds == []


def test_sender_declines_when_loopback_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        voice_out,
        "loopback_check",
        lambda *a, **k: LoopbackResult(ok=False, reason="default_mic_silent", rms=0.0001),
    )
    fake = FakeSender()
    sender = VoiceSender(_config(), fake, tts=FakeTts())
    result = sender.send("filehelper", "你好")
    assert result.detail == "voice_loopback_default_mic_silent"
    assert fake.gui.holds == []


def test_sender_declines_without_voice_button() -> None:
    fake = FakeSender(rect=None)
    sender = VoiceSender(_config(), fake, tts=FakeTts())
    result = sender.send("filehelper", "你好")
    assert result.detail == "voice_button_not_found"
    assert fake.gui.holds == []


def test_sender_confirms_by_new_voice_row() -> None:
    fake = FakeSender()
    fake.db.new_rows = [{"type": "语音", "sort_seq": 101}]
    sender = VoiceSender(_config(), fake, tts=FakeTts())
    result = sender.send("filehelper", "你好")
    assert result.ok is True
    assert fake.gui.holds == [(20, 30)]
    assert fake.restored == 1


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
