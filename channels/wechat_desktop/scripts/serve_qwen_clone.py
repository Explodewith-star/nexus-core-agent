"""Run the vetted reference voice in the separately provisioned CUDA environment."""

from __future__ import annotations

import argparse
import io
import json
import logging
import math
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import soundfile
import torch
from qwen_tts import Qwen3TTSModel

LOGGER = logging.getLogger(__name__)


class InvalidAudioError(ValueError):
    pass


def _exit_when_parent_closes_pipe() -> None:
    sys.stdin.buffer.read(1)
    os._exit(0)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--ready-file", type=Path, required=True)
    parser.add_argument("--min-seconds", type=float, required=True)
    parser.add_argument("--max-seconds", type=float, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    threading.Thread(target=_exit_when_parent_closes_pipe, daemon=True).start()
    if not torch.cuda.is_available():
        raise RuntimeError("Qwen voice cloning requires CUDA")
    path = args.reference.resolve(strict=True)
    transcript = path.with_suffix(".txt").read_text(encoding="utf-8-sig").strip()
    reference, rate = soundfile.read(path, dtype="float32")
    if (
        rate != 24_000
        or reference.ndim != 1
        or not 3 <= len(reference) / rate <= 30
        or not 1 <= len(transcript) <= 800
    ):
        raise ValueError("Invalid reference WAV or transcript")
    model = Qwen3TTSModel.from_pretrained(
        str(args.model_dir.resolve(strict=True)),
        device_map="cuda:0",
        dtype=torch.bfloat16,
        attn_implementation="sdpa",
        local_files_only=True,
    )
    with torch.inference_mode():
        prompt = model.create_voice_clone_prompt(
            ref_audio=(reference, rate), ref_text=transcript, x_vector_only_mode=False
        )
    lock = threading.Lock()
    max_tokens = math.ceil(args.max_seconds * 12.5) + 2

    def render(text: str) -> bytes:
        with torch.inference_mode():
            waves, sample_rate = model.generate_voice_clone(
                text=text, language="Chinese", voice_clone_prompt=prompt, max_new_tokens=max_tokens
            )
        if sample_rate != 24_000 or len(waves) != 1:
            raise InvalidAudioError("Unexpected output format")
        samples = np.asarray(waves[0])
        if (
            samples.ndim != 1
            or not args.min_seconds <= len(samples) / sample_rate <= args.max_seconds
            or not samples.size
            or not np.isfinite(samples).all()
            or np.sqrt(np.mean(samples**2)) < 0.009
            or np.max(np.abs(samples)) >= 1
        ):
            raise InvalidAudioError("Waveform outside voice limits")
        stream = io.BytesIO()
        soundfile.write(stream, samples, sample_rate, format="WAV", subtype="PCM_16")
        return stream.getvalue()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            if self.path != "/speech":
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if self.headers.get_content_type() != "application/json" or not 0 < length <= 2048:
                    raise ValueError
                self.connection.settimeout(3)
                text = json.loads(self.rfile.read(length))["text"]
                if not isinstance(text, str):
                    raise ValueError
                text = text.strip()
                if (
                    len(text) > 45
                    or not any(char.isalnum() for char in text)
                    or "\n" in text
                    or "\r" in text
                ):
                    raise ValueError
            except (ValueError, TypeError, KeyError, OSError):
                self.send_error(400)
                return
            if not lock.acquire(blocking=False):
                self.send_error(429)
                return
            try:
                audio = render(text)
            except InvalidAudioError:
                self.send_error(422)
                return
            except Exception as exc:
                LOGGER.warning("Qwen synthesis failed: %s", type(exc).__name__)
                self.send_error(503)
                return
            finally:
                lock.release()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(audio)))
                self.end_headers()
                self.wfile.write(audio)
            except OSError:
                LOGGER.info("Synthesis client disconnected")

    # Warm the CUDA kernels. A single sampled waveform can fail the per-reply gate.
    try:
        render("好呀，那你慢慢说，我在听呢。")
    except InvalidAudioError as exc:
        LOGGER.warning("Warmup waveform discarded: %s", exc)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        ready_tmp = args.ready_file.with_suffix(".tmp")
        ready_tmp.write_text(str(server.server_port), encoding="ascii")
        ready_tmp.replace(args.ready_file)
        LOGGER.info("Qwen clone worker ready")
        server.serve_forever()


if __name__ == "__main__":
    main()
