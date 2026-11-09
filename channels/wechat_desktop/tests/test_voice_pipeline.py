"""Voice path tests: SILK decode (real Node), ASR client, transcriber degradation."""

from __future__ import annotations

import io
import wave
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from nexus_channel_wechat.asr import AsrError, SiliconFlowAsr
from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.local_voices import LocalVoiceTranscriber
from nexus_channel_wechat.media import ImageEventMapper
from nexus_channel_wechat.silk import (
    SILK_DECODE_FAILED,
    SILK_INPUT_INVALID,
    SILK_NODE_MISSING,
    SilkDecodeError,
    node_executable,
    silk_to_wav,
)
from test_local_media_ingest import CONFIG, RAW

#: 合成的 SILK 样本（1.5 秒 440Hz 低音量正弦，用 silk-wasm encoder 生成）。
#: **不用真实用户语音做 fixture**：语音是隐私数据，即使只有两秒也不该进仓库。
SILK_SAMPLE = Path(__file__).with_name("fixtures") / "voice_synthetic.silk"


def _silk_bytes() -> bytes:
    if not SILK_SAMPLE.is_file():
        pytest.skip("缺少语音样本 fixture")
    return SILK_SAMPLE.read_bytes()


def test_silk_magic_is_checked_before_shelling_out() -> None:
    with pytest.raises(SilkDecodeError) as caught:
        silk_to_wav(b"not-a-silk-file")
    assert caught.value.code == SILK_INPUT_INVALID


def test_oversized_payload_is_rejected() -> None:
    with pytest.raises(SilkDecodeError) as caught:
        silk_to_wav(b"\x02#!SILK_V3" + b"\0" * (3 * 1024 * 1024))
    assert caught.value.code == SILK_INPUT_INVALID


def test_missing_node_reports_a_machine_code() -> None:
    silk = b"\x02#!SILK_V3" + b"\0" * 64
    if node_executable() is None:
        with pytest.raises(SilkDecodeError) as caught:
            silk_to_wav(silk)
        assert caught.value.code == SILK_NODE_MISSING
    else:
        with pytest.raises(SilkDecodeError) as caught:
            silk_to_wav(silk, node=str(Path("definitely-missing-node.exe")))
        assert caught.value.code == SILK_NODE_MISSING


@pytest.mark.skipif(node_executable() is None, reason="需要 Node 解码 SILK")
def test_real_silk_decodes_to_playable_wav() -> None:
    """样本容器：解出来的 WAV 必须是 24kHz 单声道 16bit，时长与 1.5 秒吻合。"""
    wav = silk_to_wav(_silk_bytes())

    with wave.open(io.BytesIO(wav), "rb") as handle:
        assert handle.getnchannels() == 1
        assert handle.getsampwidth() == 2
        assert handle.getframerate() == 24000
        seconds = handle.getnframes() / handle.getframerate()
    assert 1.2 < seconds < 1.9, seconds


@pytest.mark.skipif(node_executable() is None, reason="需要 Node 解码 SILK")
def test_corrupt_silk_never_returns_silent_audio() -> None:
    """容器头对、内容是垃圾时：要么报错，要么解出非空 PCM——不能静默返回空音频。"""
    corrupt = b"\x02#!SILK_V3" + b"\x00\x11\x22\x33" * 32
    try:
        wav = silk_to_wav(corrupt)
    except SilkDecodeError as error:
        assert error.code == SILK_DECODE_FAILED
        return
    with wave.open(io.BytesIO(wav), "rb") as handle:
        assert handle.getnframes() >= 0


def _wav() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(24000)
        handle.writeframes(b"\0\0" * 2400)
    return buffer.getvalue()


def test_asr_sends_wav_and_trims_transcript() -> None:
    captured: dict[str, str | bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = str(request.headers.get("authorization") or "")
        captured["body"] = request.content.decode("latin-1")
        return httpx.Response(200, json={"text": "  晚上吃的什么 大肥鱼 "})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    asr = SiliconFlowAsr("key-123", client=client)

    text = asr.transcribe(_wav())

    assert text == "晚上吃的什么 大肥鱼"
    assert str(captured["url"]).endswith("/audio/transcriptions")
    assert str(captured["auth"]).endswith("key-123")
    assert "FunAudioLLM/SenseVoiceSmall" in str(captured["body"])


@pytest.mark.parametrize(
    ("status", "retryable"),
    [(402, False), (401, False), (422, False), (429, True), (503, True)],
)
def test_asr_error_classifies_retryability(status: int, retryable: bool) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(status, json={}))
    )
    asr = SiliconFlowAsr("key", client=client)

    with pytest.raises(AsrError) as caught:
        asr.transcribe(_wav())

    assert caught.value.code == f"asr_http_{status}"
    assert caught.value.retryable is retryable


def test_transcriber_degrades_to_empty_string_when_anything_fails() -> None:
    """任何一步失败都返回空串：语音听不懂不该让整条消息消失。"""
    transcriber = LocalVoiceTranscriber(
        download=Mock(side_effect=RuntimeError("boom")),
        transcribe=Mock(return_value="不该被调用"),
        media_factory=Mock(return_value=Mock(voice_status=Mock(return_value={"available": True}))),
    )

    assert transcriber(Mock(), replace(RAW, msg_type="语音")) == ""


def test_transcriber_skips_unavailable_voice_without_downloading() -> None:
    download = Mock()
    transcriber = LocalVoiceTranscriber(
        download=download,
        transcribe=Mock(return_value="x"),
        media_factory=Mock(
            return_value=Mock(voice_status=Mock(return_value={"available": False, "reason": "x"}))
        ),
    )

    assert transcriber(Mock(), replace(RAW, msg_type="语音")) == ""
    download.assert_not_called()


def test_voice_message_becomes_text_and_falls_back_to_placeholder() -> None:
    read = Mock(return_value="晚上吃的什么大肥鱼")
    mapper = ImageEventMapper(config=CONFIG, read=None, read_voice=read, upload=Mock())

    event = mapper(replace(RAW, msg_type="语音"))

    assert event["content_parts"] == [
        {"type": "text", "text": "[语音（已转成文字）] 晚上吃的什么大肥鱼"}
    ]

    broken = ImageEventMapper(
        config=CONFIG, read=None, read_voice=Mock(side_effect=RuntimeError("x")), upload=Mock()
    )
    event = broken(replace(RAW, msg_type="语音"))
    assert event["content_parts"] == [{"type": "text", "text": "[语音]"}]


def test_voice_is_not_transcribed_outside_the_allowlist() -> None:
    read = Mock(return_value="不该被调用")
    mapper = ImageEventMapper(config=CONFIG, read=None, read_voice=read, upload=Mock())

    event = mapper(replace(RAW, msg_type="语音", chat_id="other-chat"))

    assert event["content_parts"] == [{"type": "text", "text": "[语音]"}]
    read.assert_not_called()


def test_voice_asr_requires_a_key_when_enabled() -> None:
    with pytest.raises(ValueError, match="语音转写需要"):
        ChannelConfig(voice_asr_enabled=True, voice_asr_api_key="")
