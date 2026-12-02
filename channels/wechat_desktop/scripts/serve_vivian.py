"""Run the locally provisioned Vivian model on Windows loopback."""

from __future__ import annotations

import argparse
import io
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import soundfile
import torch
from qwen_tts import Qwen3TTSModel

LOGGER = logging.getLogger(__name__)
INSTRUCTION = "用普通话，像微信里在跟熟人说话。自然接话，停顿短一点，尾音轻。"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8769)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if not torch.cuda.is_available():
        raise RuntimeError("Vivian requires a CUDA device for the pilot")
    model = Qwen3TTSModel.from_pretrained(
        str(args.model_dir.resolve(strict=True)),
        device_map="cuda:0",
        dtype=torch.bfloat16,
        attn_implementation="sdpa",
        local_files_only=True,
    )
    lock = threading.Lock()

    def render(text: str) -> bytes:
        with torch.inference_mode():
            waves, rate = model.generate_custom_voice(
                text=text, language="Chinese", speaker="Vivian", instruct=INSTRUCTION
            )
        if rate != 24000 or len(waves) != 1 or not 0.8 <= len(waves[0]) / rate <= 12:
            raise ValueError("waveform outside the pilot limits")
        samples = np.asarray(waves[0])
        if not np.isfinite(samples).all() or np.sqrt(np.mean(samples**2)) < 0.009:
            raise ValueError("waveform has no usable speech level")
        stream = io.BytesIO()
        soundfile.write(stream, samples, rate, format="WAV", subtype="PCM_16")
        return stream.getvalue()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/ready":
                self.send_error(404)
                return
            self.send_response(204)
            self.end_headers()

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
                if not isinstance(text, str) or not 1 <= len(text.strip()) <= 45:
                    raise ValueError
            except (ValueError, TypeError, KeyError, OSError):
                self.send_error(400)
                return
            if not lock.acquire(blocking=False):
                self.send_error(503)
                return
            try:
                audio = render(text.strip())
            except Exception as exc:
                LOGGER.warning("Vivian synthesis failed: %s", type(exc).__name__)
                self.send_error(503)
                return
            finally:
                lock.release()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(audio)))
            self.end_headers()
            try:
                self.wfile.write(audio)
            except OSError:
                LOGGER.info("Synthesis client disconnected")

    render("我在，等你说完。")
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        LOGGER.info("Vivian ready on loopback port %d", args.port)
        server.serve_forever()


if __name__ == "__main__":
    main()
