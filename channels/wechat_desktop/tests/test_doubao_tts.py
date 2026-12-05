from __future__ import annotations

import asyncio
import base64
import json
import runpy
from collections.abc import AsyncIterator
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

import httpx
import pytest

from nexus_channel_wechat.__main__ import _build_voice_sender
from nexus_channel_wechat.config import DOUBAO_DEFAULT_SPEAKER, ChannelConfig
from nexus_channel_wechat.doubao_tts import RESOURCE, SAMPLE_RATE, URL, DoubaoTts
from nexus_channel_wechat.sender import UiaSender
from nexus_channel_wechat.tts import SiliconFlowTts, TtsError, TtsResult, VivianTts
from nexus_channel_wechat.tts_provider import build_tts, voice_description
from nexus_channel_wechat.wav import WavInfo, parse_wav

CFG = ChannelConfig.from_env(
    {
        "NEXUS_CHANNEL_VOICE_SEND_ENABLED": "true",
        "NEXUS_CHANNEL_VOICE_TTS_PROVIDER": "Doubao",
        "NEXUS_CHANNEL_VOICE_VIVIAN_PORT": "8769",
        "NEXUS_CHANNEL_VOICE_DOUBAO_API_KEY": "dummy-fixture",
        "NEXUS_CHANNEL_VOICE_MIN_SECONDS": "0",
        "NEXUS_CHANNEL_VOICE_MAX_SECONDS": "1",
    }
)
END = b'{"code":20000000,"message":"OK","data":null}'
TEXT = "哪家的？我记一下。"


class Chunks(httpx.AsyncByteStream):
    def __init__(self, *parts: bytes, delay: float = 0, interrupt: bool = False) -> None:
        self.parts = parts
        self.delay = delay
        self.interrupt = interrupt
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for part in self.parts:
            await asyncio.sleep(self.delay)
            yield part
        if self.interrupt:
            raise httpx.ReadError("fixture interrupted")

    async def aclose(self) -> None:
        self.closed = True


def audio(pcm: bytes) -> bytes:
    return json.dumps({"code": 0, "data": base64.b64encode(pcm).decode()}).encode() + b"\n"


def test_request_and_wav_survive_split_and_coalesced_records() -> None:
    first = audio(b"\x01")
    stream = Chunks(first[:5], first[5:] + audio(b"\x00\x02\x00"), b"\r\n" + END)
    handler = Mock(return_value=httpx.Response(200, stream=stream))
    tts = DoubaoTts(CFG, transport=httpx.MockTransport(handler))
    result = tts.synthesize("[偷笑]" + TEXT)
    request = handler.call_args.args[0]
    assert request.method == "POST" and str(request.url) == URL
    assert request.headers["X-Api-Key"] == CFG.voice_doubao_api_key
    assert request.headers["X-Api-Resource-Id"] == result.model == RESOURCE
    assert UUID(request.headers["X-Api-Request-Id"]).version == 4
    assert json.loads(request.content) == {
        "user": {"uid": "nexus-wechat"},
        "req_params": {
            "text": TEXT,
            "speaker": DOUBAO_DEFAULT_SPEAKER,
            "audio_params": {"format": "pcm", "sample_rate": SAMPLE_RATE},
        },
    }
    info = parse_wav(result.wav)
    assert (info.bits, info.channels, info.sample_rate, info.data) == (
        16,
        1,
        SAMPLE_RATE,
        b"\x01\x00\x02\x00",
    )
    assert result.voice == DOUBAO_DEFAULT_SPEAKER
    assert stream.closed and handler.call_count == 1


@pytest.mark.parametrize(
    ("stream", "error"),
    [
        (Chunks(audio(b"12")), "incomplete"),
        (Chunks(audio(b"12"), b'{"code":0'), "protocol"),
        (Chunks(b'{"code":0,"data":"A==="}\n' + END), "protocol"),
        (Chunks(END, b"\n" + END), "protocol"),
        (Chunks(b'{"code":false}\n' + END), "protocol"),
        (Chunks(audio(b"\0\0") + END), "invalid_pcm"),
        (Chunks(audio(b"1") + END), "invalid_pcm"),
        (Chunks(audio(b"RIFFbad!") + END), "invalid_pcm"),
        (Chunks(END), "invalid_pcm"),
        (Chunks(audio(b"aa" * SAMPLE_RATE), audio(b"aa") + END), "audio_too_long"),
        (Chunks(b" " * 70_000), "record_too_large"),
        (Chunks(audio(b"12"), interrupt=True), "transport"),
        (Chunks(audio(b"12"), END, delay=0.09), "timeout"),
        (
            Chunks(
                audio(b"12"), b'{"code":45000000,"message":"quota exceeded for types: concurrency"}'
            ),
            "rate_limited",
        ),
        (Chunks(b'{"code":45000000,"message":"quota exceeded for types: tts_lifetime"}'), "quota"),
        (Chunks(b'{"code":45000000,"message":"speaker permission denied"}'), "auth"),
        (Chunks(b'{"code":55000000}'), "service_55000000"),
    ],
)
def test_incomplete_or_invalid_response_discards_all_audio(stream: Chunks, error: str) -> None:
    handler = Mock(return_value=httpx.Response(200, stream=stream))
    cfg = replace(CFG, voice_tts_timeout_seconds=0.15 if error == "timeout" else 3)
    tts = DoubaoTts(cfg, transport=httpx.MockTransport(handler))
    with pytest.raises(TtsError, match=f"^tts_doubao_{error}$"):
        tts.synthesize(TEXT)
    assert handler.call_count == 1 and stream.closed


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, "auth"),
        (403, "auth"),
        (402, "quota"),
        (429, "rate_limited"),
        (503, "service_503"),
    ],
)
def test_http_error_closes_once(status: int, error: str) -> None:
    stream = Chunks(b"private server details")
    handler = Mock(return_value=httpx.Response(status, stream=stream))
    with pytest.raises(TtsError, match=f"^tts_doubao_{error}$"):
        DoubaoTts(CFG, transport=httpx.MockTransport(handler)).synthesize(TEXT)
    assert handler.call_count == 1 and stream.closed


def test_http_403_identifies_the_missing_resource_grant() -> None:
    stream = Chunks(b'{"header":{"code":45000000,"message":"resource not granted"}}')
    handler = Mock(return_value=httpx.Response(403, stream=stream))
    with pytest.raises(TtsError, match="tts_doubao_resource_not_granted"):
        DoubaoTts(CFG, transport=httpx.MockTransport(handler)).synthesize(TEXT)
    assert handler.call_count == 1 and stream.closed


@pytest.mark.parametrize(
    "text",
    [
        "[笑]！",
        "【台账】还有三条。",
        "你说的[笑]是什么意思？",
        "*不知道的动作*我记一下。",
        "看看 https://example.com",
        "@小华 你看。",
        "第一段\n第二段",
        "鱼" * 121,
    ],
)
def test_unspeakable_text_never_calls_cloud(text: str) -> None:
    handler = Mock()
    with pytest.raises(TtsError, match="tts_text_unspeakable"):
        DoubaoTts(CFG, transport=httpx.MockTransport(handler)).synthesize(text)
    handler.assert_not_called()


def test_explicit_selection_and_legacy_defaults() -> None:
    for cfg, expected in [
        (CFG, DoubaoTts),
        (replace(CFG, voice_tts_provider=""), VivianTts),
        (
            replace(CFG, voice_tts_provider="", voice_vivian_port=0, voice_tts_api_key="test"),
            SiliconFlowTts,
        ),
        (replace(CFG, voice_tts_provider="siliconflow", voice_tts_api_key="test"), SiliconFlowTts),
    ]:
        tts = build_tts(cfg)
        try:
            assert isinstance(tts, expected)
        finally:
            tts.close()
    assert CFG.voice_doubao_api_key not in repr(CFG) + voice_description(CFG)


@pytest.mark.parametrize(
    ("cfg", "error"),
    [
        (replace(CFG, voice_doubao_api_key="", voice_tts_api_key="test"), "tts_doubao_key_missing"),
        (replace(CFG, voice_tts_provider="typo"), "tts_provider_unknown"),
        (replace(CFG, voice_tts_provider="siliconflow"), "tts_siliconflow_key_missing"),
        (replace(CFG, voice_tts_provider="vivian", voice_vivian_port=0), "tts_vivian_port_missing"),
    ],
)
def test_channel_starts_without_voice_on_config_error(
    cfg: ChannelConfig, error: str, caplog: pytest.LogCaptureFixture
) -> None:
    with ExitStack() as stack:
        assert _build_voice_sender(cfg, Mock(spec=UiaSender), stack) is None
    assert error in caplog.text
    assert "dummy-fixture" not in caplog.text


@pytest.mark.parametrize("status_fails", [True, False])
def test_channel_closes_tts_on_status_failure_or_at_shutdown(status_fails: bool) -> None:
    with (
        patch("nexus_channel_wechat.__main__.build_tts") as factory,
        patch("nexus_channel_wechat.voice_out.VoiceSender") as sender,
    ):
        if status_fails:
            sender.return_value.status.side_effect = RuntimeError("audio driver")
        with ExitStack() as stack:
            result = _build_voice_sender(CFG, Mock(spec=UiaSender), stack)
            assert (result is None) == status_fails
            assert factory.return_value.close.call_count == int(status_fails)
        factory.return_value.close.assert_called_once_with()


def test_fixed_audition_creates_six_manifest_entries_without_using_live_provider(
    tmp_path: Path,
) -> None:
    out = tmp_path / "audition"
    wav = WavInfo(channels=1, sample_rate=SAMPLE_RATE, bits=16, data=b"12" * 2400).to_wav()
    old = replace(CFG, voice_tts_provider="vivian", voice_doubao_speaker="other")
    with patch("nexus_channel_wechat.tts_provider.build_tts") as factory:
        probe = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "probe_voice_out.py"))
        synth = factory.return_value.synthesize
        synth.return_value = TtsResult(wav=wav, model=RESOURCE, voice=DOUBAO_DEFAULT_SPEAKER)
        assert probe["cmd_audition"](old, out) == 0
        assert probe["cmd_audition"](old, out) == 2
        assert synth.call_count == 6
        assert factory.return_value.close.call_count == 2
        selected = factory.call_args.args[0]
        assert selected.voice_tts_provider == "doubao"
        assert selected.voice_doubao_speaker == DOUBAO_DEFAULT_SPEAKER
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["samples"]) == 6 and manifest["provider"] == "doubao"
    assert [s["text"] for s in manifest["samples"]] == [c.args[0] for c in synth.call_args_list]
    assert all((out / s["file"]).read_bytes() == wav for s in manifest["samples"])
    assert old.voice_tts_provider == "vivian"
