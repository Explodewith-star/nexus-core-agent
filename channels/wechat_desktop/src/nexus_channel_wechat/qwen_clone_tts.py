"""Own a warmed, local Qwen voice-clone worker for the channel lifetime."""

from __future__ import annotations

import logging
import math
import subprocess
import tempfile
import time
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from threading import Event, Lock

import httpx

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.tts import TtsError, TtsResult
from nexus_channel_wechat.wav import WavError, check_speakable, parse_wav

LOGGER = logging.getLogger(__name__)
VOICE = "大肥鱼本地复刻"
MODEL_SIZES = frozenset({"0.6b", "1.7b"})
_CHANNEL_ROOT = Path(__file__).resolve().parents[2]
_STATE = _CHANNEL_ROOT.parents[1] / ".state"
_STARTUP_SECONDS = 45
_STARTUP_RETRY_SECONDS = 15


class QwenCloneTts:
    def __init__(self, config: ChannelConfig) -> None:
        size = config.voice_qwen_model_size
        if size not in MODEL_SIZES:
            raise TtsError("tts_qwen_model_size_invalid")
        self._model = f"Qwen3-TTS 12Hz {size.upper()} Base"
        self._python = _STATE / "qwen-voice-env" / "Scripts" / "python.exe"
        self._model_dir = _STATE / f"qwen3-tts-base-{size}"
        self._reference = _STATE / "qwen-clone-runtime" / "reference.wav"
        self._worker = _CHANNEL_ROOT / "scripts" / "serve_qwen_clone.py"
        self._log = self._reference.parent / "worker.log"
        if not self._python.is_file() or not self._worker.is_file():
            raise TtsError("tts_qwen_runtime_missing")
        if not (self._model_dir / "model.safetensors").is_file():
            raise TtsError("tts_qwen_model_missing")
        if not self._reference.is_file() or not self._reference.with_suffix(".txt").is_file():
            raise TtsError("tts_qwen_reference_missing")
        self._min = config.voice_min_seconds
        self._max = config.voice_max_seconds
        if not (math.isfinite(self._min) and 0 <= self._min < self._max <= 60):
            raise TtsError("tts_qwen_duration_invalid")
        self._max_bytes = math.ceil(self._max * 48_000) + 256
        self._client = httpx.Client(
            timeout=httpx.Timeout(config.voice_tts_timeout_seconds, connect=0.5), trust_env=False
        )
        self._process: subprocess.Popen[bytes] | None = None
        self._ready: tuple[subprocess.Popen[bytes], int] | None = None
        self._lock = Lock()
        self._closed = Event()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qwen-warmup")
        self._warmup: Future[int] | None = None
        self._retry_at = 0.0

    def start(self) -> int:
        with self._lock:
            ready = self._running_worker()
            if ready is not None:
                return ready[1]
            warming = self._schedule_warmup()
        if warming is None:
            raise TtsError("tts_qwen_unavailable")
        try:
            return warming.result()
        except CancelledError as exc:
            raise TtsError("tts_qwen_unavailable") from exc

    def prewarm(self) -> None:
        """Keep CUDA initialization off the channel's send and polling paths."""
        with self._lock:
            if self._running_worker() is None:
                self._schedule_warmup()

    def _running_worker(self) -> tuple[subprocess.Popen[bytes], int] | None:
        if self._ready is not None and self._ready[0].poll() is None:
            return self._ready
        return None

    def _schedule_warmup(self) -> Future[int] | None:
        """Coalesce startup and recovery requests while holding the lifecycle lock."""
        if self._closed.is_set() or time.monotonic() < self._retry_at:
            return None
        if self._warmup is None or self._warmup.done():
            self._warmup = self._executor.submit(self._start_worker)
        return self._warmup

    def _start_worker(self) -> int:
        try:
            return self._spawn_worker()
        except TtsError as exc:
            with self._lock:
                self._retry_at = time.monotonic() + _STARTUP_RETRY_SECONDS
            self._stop()
            if not self._closed.is_set():
                LOGGER.warning("tts.qwen_warmup_failed code=%s model=%s", exc.code, self._model)
            raise

    def _spawn_worker(self) -> int:
        self._stop()
        if self._closed.is_set():
            raise TtsError("tts_qwen_unavailable")
        started = time.monotonic()
        try:
            with tempfile.TemporaryDirectory(prefix="nexus-qwen-") as directory:
                ready = Path(directory) / "ready.port"
                command = [
                    str(self._python),
                    "-u",
                    str(self._worker),
                    "--model-dir",
                    str(self._model_dir),
                    "--reference",
                    str(self._reference),
                    "--ready-file",
                    str(ready),
                    "--min-seconds",
                    str(self._min),
                    "--max-seconds",
                    str(self._max),
                ]
                with self._log.open("ab") as log:
                    self._process = subprocess.Popen(  # noqa: S603 - fixed, absolute local executable
                        command,
                        cwd=self._worker.parent,
                        stdin=subprocess.PIPE,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                while not self._closed.is_set() and self._process.poll() is None:
                    if ready.is_file():
                        port = int(ready.read_text(encoding="ascii"))
                        if not 0 < port < 65536:
                            break
                        with self._lock:
                            if self._closed.is_set():
                                raise TtsError("tts_qwen_unavailable")
                            self._ready = (self._process, port)
                        LOGGER.info(
                            "tts.qwen_ready elapsed_s=%.2f model=%s",
                            time.monotonic() - started,
                            self._model,
                        )
                        return port
                    if time.monotonic() - started >= _STARTUP_SECONDS:
                        raise TtsError("tts_qwen_startup_timeout")
                    self._closed.wait(0.1)
        except (OSError, ValueError) as exc:
            raise TtsError("tts_qwen_startup_failed") from exc
        raise TtsError("tts_qwen_startup_failed")

    def _stop(self) -> None:
        with self._lock:
            self._ready = None
        process, self._process = self._process, None
        if process is None:
            return
        if process.stdin is not None:
            with suppress(OSError):
                process.stdin.close()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def close(self) -> None:
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            self._ready = None
        self._executor.shutdown(wait=True, cancel_futures=True)
        try:
            self._stop()
        finally:
            self._client.close()

    def synthesize(self, text: str) -> TtsResult:
        with self._lock:
            ready = self._running_worker()
            if ready is None:
                if self._warmup is not None:
                    self._schedule_warmup()
                raise TtsError("tts_qwen_unavailable")
        process, port = ready
        started = time.monotonic()
        try:
            with self._client.stream(
                "POST", f"http://127.0.0.1:{port}/speech", json={"text": text}
            ) as response:
                if response.status_code == 400:
                    raise TtsError("tts_text_unspeakable")
                if response.status_code == 422:
                    raise TtsError("tts_qwen_invalid_audio")
                response.raise_for_status()
                if response.headers.get("content-type") != "audio/wav":
                    raise TtsError("tts_qwen_invalid_audio")
                wav = bytearray()
                for part in response.iter_bytes():
                    if len(wav) + len(part) > self._max_bytes:
                        raise TtsError("tts_qwen_invalid_audio")
                    wav.extend(part)
        except httpx.TimeoutException as exc:
            self._recover_worker(process)
            raise TtsError("tts_qwen_timeout") from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code >= 500:
                self._recover_worker(process)
            raise TtsError("tts_qwen_unavailable") from exc
        except httpx.HTTPError as exc:
            self._recover_worker(process)
            raise TtsError("tts_qwen_unavailable") from exc
        try:
            info = parse_wav(bytes(wav))
            if info.sample_rate != 24_000 or info.channels != 1 or len(info.data) % 2:
                raise WavError("wav_format_invalid")
            check_speakable(info, min_seconds=self._min, max_seconds=self._max)
        except WavError as exc:
            raise TtsError("tts_qwen_invalid_audio") from exc
        LOGGER.info(
            "tts.qwen_success audio_s=%.2f elapsed_s=%.2f", info.seconds, time.monotonic() - started
        )
        return TtsResult(wav=bytes(wav), model=self._model, voice=VOICE)

    def _recover_worker(self, process: subprocess.Popen[bytes]) -> None:
        with self._lock:
            if self._ready is None or self._ready[0] is not process:
                return
            self._ready = None
            self._warmup = self._executor.submit(self._start_worker)
