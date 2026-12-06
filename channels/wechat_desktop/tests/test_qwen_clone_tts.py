from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import httpx
import pytest

from nexus_channel_wechat import qwen_clone_tts
from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.qwen_clone_tts import VOICE, QwenCloneTts
from nexus_channel_wechat.tts import TtsError
from nexus_channel_wechat.tts_provider import build_tts, voice_description
from nexus_channel_wechat.wav import WavInfo, parse_wav


@pytest.fixture
def provisioned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ChannelConfig:
    monkeypatch.setattr(qwen_clone_tts, "_STATE", tmp_path)
    monkeypatch.setattr(qwen_clone_tts, "_CHANNEL_ROOT", tmp_path)
    for name in (
        "qwen-voice-env/Scripts/python.exe",
        "qwen3-tts-base-1.7b/model.safetensors",
        "qwen-clone-runtime/reference.wav",
        "qwen-clone-runtime/reference.txt",
        "scripts/serve_qwen_clone.py",
    ):
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    return ChannelConfig(
        voice_send_enabled=True,
        voice_tts_provider="qwen_clone",
        voice_vivian_port=8769,
        voice_tts_timeout_seconds=16,
        voice_max_seconds=2,
    )


def test_status_checks_assets_without_starting_cuda(
    provisioned: ChannelConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = Mock(side_effect=AssertionError("status must not start CUDA"))
    monkeypatch.setattr(QwenCloneTts, "start", start)
    tts = build_tts(provisioned, warmup_local=False)
    try:
        assert isinstance(tts, QwenCloneTts)
        assert VOICE in voice_description(provisioned)
        with pytest.raises(TtsError, match="tts_qwen_unavailable"):
            tts.synthesize("我在呢。")
    finally:
        tts.close()
    start.assert_not_called()


def test_missing_reference_reports_configuration_error(
    provisioned: ChannelConfig, tmp_path: Path
) -> None:
    (tmp_path / "qwen-clone-runtime" / "reference.txt").unlink()
    with pytest.raises(TtsError, match="tts_qwen_reference_missing"):
        build_tts(provisioned)


@pytest.mark.parametrize("size", ["1.7b", "0.6b"])
def test_worker_lifetime_and_short_reply(
    provisioned: ChannelConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, size: str
) -> None:
    model = tmp_path / f"qwen3-tts-base-{size}"
    model.mkdir(exist_ok=True)
    (model / "model.safetensors").touch()
    process = Mock(spec=subprocess.Popen)
    process.stdin = Mock()
    process.poll.return_value = None

    def spawn(command: list[str], **kwargs: object) -> Mock:
        assert kwargs["stdin"] == subprocess.PIPE
        assert Path(command[command.index("--model-dir") + 1]) == model
        Path(command[command.index("--ready-file") + 1]).write_text("50000", encoding="ascii")
        return process

    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=spawn))
    source = WavInfo(channels=1, sample_rate=24_000, bits=16, data=b"ab" * 24_000)
    mocked = Mock(
        return_value=httpx.Response(
            200,
            content=source.to_wav(),
            headers={"content-type": "audio/wav"},
        )
    )
    tts = build_tts(replace(provisioned, voice_qwen_model_size=size))
    assert isinstance(tts, QwenCloneTts)
    tts._client.close()
    tts._client = httpx.Client(transport=httpx.MockTransport(mocked), trust_env=False)
    try:
        assert tts.start() == 50000
        response = tts.synthesize("我在，慢慢说。")
        assert response.voice == VOICE
        assert response.model == f"Qwen3-TTS 12Hz {size.upper()} Base"
        assert parse_wav(response.wav) == source
        assert str(mocked.call_args.args[0].url) == "http://127.0.0.1:50000/speech"
    finally:
        tts.close()
    process.stdin.close.assert_called_once()
    process.wait.assert_called_once_with(timeout=1)
    process.kill.assert_not_called()


def test_config_selects_candidate_and_rejects_unknown_model_size(
    provisioned: ChannelConfig,
) -> None:
    channel = ChannelConfig.from_env(
        {
            "NEXUS_CHANNEL_VOICE_QWEN_MODEL_SIZE": "0.6B",
            "NEXUS_CHANNEL_VOICE_TTS_PROVIDER": "qwen_clone",
        }
    )
    assert channel.voice_qwen_model_size == "0.6b"
    assert "model_size=0.6b" in voice_description(channel)
    with pytest.raises(TtsError, match="tts_qwen_model_size_invalid"):
        build_tts(replace(provisioned, voice_qwen_model_size="unknown"), warmup_local=False)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "tts_text_unspeakable"),
        (422, "tts_qwen_invalid_audio"),
        (429, "tts_qwen_unavailable"),
        (200, "tts_qwen_invalid_audio"),
    ],
)
def test_invalid_audio_or_worker_error_declines(
    provisioned: ChannelConfig, status: int, code: str
) -> None:
    with pytest.raises(TtsError, match="tts_qwen_duration_invalid"):
        QwenCloneTts(replace(provisioned, voice_max_seconds=61))
    tts = QwenCloneTts(provisioned)
    tts._process = Mock()
    tts._process.poll.return_value = None
    tts._ready = (tts._process, 50000)
    tts._client.close()
    tts._client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                status, content=b"bad", headers={"content-type": "audio/wav"}
            )
        )
    )
    try:
        with pytest.raises(TtsError, match=code):
            tts.synthesize("我在呢。")
        assert tts._process is not None
    finally:
        tts.close()


@pytest.mark.parametrize("outage", ["timeout", "worker_exit", "server_error"])
def test_restarts_failed_worker_without_waiting_on_reply_thread(
    provisioned: ChannelConfig, monkeypatch: pytest.MonkeyPatch, outage: str
) -> None:
    instances: list[Mock] = []
    recovering = Event()
    finish_warmup = Event()

    def spawn(command: list[str], **kwargs: object) -> Mock:
        process = Mock()
        process.stdin = Mock()
        process.poll.return_value = None
        instances.append(process)
        if len(instances) == 2:
            recovering.set()
            assert finish_warmup.wait(timeout=5)
        ready = Path(command[command.index("--ready-file") + 1])
        ready.write_text(str(50000 + len(instances)), encoding="ascii")
        return process

    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=spawn))
    tts = build_tts(provisioned)
    assert isinstance(tts, QwenCloneTts)
    tts._client.close()
    wave = WavInfo(channels=1, sample_rate=24_000, bits=16, data=b"ab" * 24_000)

    def send(request: httpx.Request) -> httpx.Response:
        if request.url.port == 50001:
            if outage == "timeout":
                raise httpx.ReadTimeout("fixture")
            if outage == "server_error":
                return httpx.Response(503)
            raise AssertionError("dead worker should not receive a request")
        assert request.url.port == 50002
        return httpx.Response(200, content=wave.to_wav(), headers={"content-type": "audio/wav"})

    transport = Mock(side_effect=send)
    tts._client = httpx.Client(transport=httpx.MockTransport(transport))
    try:
        if outage == "worker_exit":
            instances[0].poll.return_value = 1
        code = "tts_qwen_timeout" if outage == "timeout" else "tts_qwen_unavailable"
        with pytest.raises(TtsError, match=code):
            tts.synthesize("我在呢。")
        assert recovering.wait(timeout=2)
        with pytest.raises(TtsError, match="tts_qwen_unavailable"):
            tts.synthesize("你慢慢说。")
        instances[0].stdin.close.assert_called_once()
        finish_warmup.set()
        assert tts.start() == 50002
        assert parse_wav(tts.synthesize("我听着呢。").wav) == wave
        assert len(instances) == 2
        assert transport.call_count == (1 if outage == "worker_exit" else 2)
    finally:
        finish_warmup.set()
        tts.close()


def test_failed_prewarm_respects_retry_delay_and_can_recover(
    provisioned: ChannelConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = Mock(spec=subprocess.Popen)
    process.stdin = Mock()
    process.poll.return_value = None

    def spawn(command: list[str], **kwargs: object) -> Mock:
        Path(command[command.index("--ready-file") + 1]).write_text("50000", encoding="ascii")
        return process

    start_worker = Mock(side_effect=OSError("missing CUDA runtime"))
    monkeypatch.setattr(subprocess, "Popen", start_worker)
    tts = QwenCloneTts(provisioned)
    try:
        with pytest.raises(TtsError, match="tts_qwen_startup_failed"):
            tts.start()
        with pytest.raises(TtsError, match="tts_qwen_unavailable"):
            tts.synthesize("我在呢。")
        start_worker.assert_called_once()
        start_worker.side_effect = spawn
        tts._retry_at = 0.0
        assert tts.start() == 50000
        assert start_worker.call_count == 2
    finally:
        tts.close()
