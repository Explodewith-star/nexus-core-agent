"""Volcengine V3 HTTP Chunked TTS. Each reply owns one request and its connection."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator

import httpx

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.tts import MAX_TTS_CHARS, TtsError, TtsResult
from nexus_channel_wechat.wav import WavError, WavInfo, check_speakable

LOGGER = logging.getLogger("nexus.channel.wechat.tts")
URL = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
RESOURCE = "seed-tts-2.0"
SAMPLE_RATE = 24_000
_ACTION = r"(?:笑|偷笑|害羞|开心|叉腰|laugh|shy)"
_TAG = rf"(?:\[{_ACTION}\]|【{_ACTION}】|（{_ACTION}）|\*{_ACTION}\*)"
_EDGE_TAGS = re.compile(rf"^(?:{_TAG}\s*)+|(?:\s*{_TAG})+$")


def _spoken_text(text: str) -> str:
    body = _EDGE_TAGS.sub("", text.strip()).strip()
    if (
        not any(char.isalnum() for char in body)
        or len(body) > MAX_TTS_CHARS
        or re.search(r"[\[\]【】（）()*\r\n@＠\x60]|https?://|www\.|\d{5,}", body, re.IGNORECASE)
    ):
        raise TtsError("tts_text_unspeakable")
    return body


async def _records(response: httpx.Response, limit: int, deadline: float) -> AsyncIterator[bytes]:
    pending = bytearray()
    async for chunk in response.aiter_bytes():
        if time.monotonic() >= deadline:
            raise TtsError("tts_doubao_timeout")
        for i, part in enumerate(chunk.split(b"\n")):
            if i:
                if pending.strip():
                    yield bytes(pending)
                pending.clear()
            if len(pending) + len(part) > limit:
                raise TtsError("tts_doubao_record_too_large")
            pending.extend(part)
    if pending.strip():
        yield bytes(pending)


def _service_error(code: int, message: object = "") -> TtsError:
    detail = message.lower() if isinstance(message, str) else ""
    if code == 429 or "concurrency" in detail:
        return TtsError("tts_doubao_rate_limited")
    if code == 402 or "quota exceeded" in detail or "insufficient balance" in detail:
        return TtsError("tts_doubao_quota")
    if "resource" in detail and ("not granted" in detail or "access denied" in detail):
        return TtsError("tts_doubao_resource_not_granted")
    if code in (401, 403) or "access denied" in detail or "permission denied" in detail:
        return TtsError("tts_doubao_auth")
    return TtsError(f"tts_doubao_service_{code}")


async def _http_error(response: httpx.Response) -> TtsError:
    # A 403 can mean a denied speaker, an exhausted trial or a concurrency limit.
    # Inspect a bounded error envelope and only log a closed set of diagnostic labels.
    body = bytearray()
    async for part in response.aiter_bytes():
        body.extend(part[: 4096 - len(body)])
        if len(body) == 4096:
            break
    detail = (
        response.headers.get("X-Api-Message", "") + " " + body.decode("utf-8", errors="replace")
    )
    detail = detail.lower()
    reason = _service_error(response.status_code, detail)
    if reason.code == "tts_doubao_resource_not_granted" or "requested grant" in detail:
        hint = "resource_grant"
    elif "speaker" in detail and "permission" in detail:
        hint = "speaker_permission"
    elif "api key" in detail or "api_key" in detail or "api-key" in detail:
        hint = "api_key"
    else:
        hint = "unspecified"
    LOGGER.warning("tts.http_error provider=doubao status=%d hint=%s", response.status_code, hint)
    return reason


class DoubaoTts:
    def __init__(
        self, config: ChannelConfig, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._config = config
        self._transport = transport

    def close(self) -> None:
        """The async request context closes the connection even on timeout or invalid audio."""

    def synthesize(self, text: str) -> TtsResult:
        body = _spoken_text(text)
        request_id = str(uuid.uuid4())
        started = time.monotonic()
        LOGGER.info(
            "tts.attempt provider=doubao speaker=%s request_id=%s",
            self._config.voice_doubao_speaker,
            request_id,
        )
        try:
            pcm = asyncio.run(self._request(body, request_id))
            if len(pcm) % 2 or not any(pcm) or pcm.startswith((b"RIFF", b"OggS", b"ID3", b"fLaC")):
                raise TtsError("tts_doubao_invalid_pcm")
            info = WavInfo(channels=1, sample_rate=SAMPLE_RATE, bits=16, data=pcm)
            try:
                check_speakable(
                    info,
                    min_seconds=self._config.voice_min_seconds,
                    max_seconds=self._config.voice_max_seconds,
                )
            except WavError as exc:
                raise TtsError(exc.code) from exc
        except TtsError as exc:
            LOGGER.warning("tts.failed request_id=%s code=%s", request_id, exc.code)
            raise
        LOGGER.info(
            "tts.success request_id=%s bytes=%d audio_s=%.2f elapsed_s=%.2f",
            request_id,
            len(pcm),
            info.seconds,
            time.monotonic() - started,
        )
        return TtsResult(wav=info.to_wav(), model=RESOURCE, voice=self._config.voice_doubao_speaker)

    async def _request(self, text: str, request_id: str) -> bytes:
        headers = {
            "X-Api-Key": self._config.voice_doubao_api_key,
            "X-Api-Resource-Id": RESOURCE,
            "X-Api-Request-Id": request_id,
        }
        payload = {
            "user": {"uid": "nexus-wechat"},
            "req_params": {
                "text": text,
                "speaker": self._config.voice_doubao_speaker,
                "audio_params": {"format": "pcm", "sample_rate": SAMPLE_RATE},
            },
        }
        budget = self._config.voice_tts_timeout_seconds
        deadline = time.monotonic() + budget
        try:
            async with (
                asyncio.timeout(budget),
                httpx.AsyncClient(timeout=budget, transport=self._transport) as client,
                client.stream("POST", URL, headers=headers, json=payload) as response,
            ):
                if response.status_code != 200:
                    raise await _http_error(response)
                return await self._read_pcm(response, deadline)
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise TtsError("tts_doubao_timeout") from exc
        except httpx.HTTPError as exc:
            raise TtsError("tts_doubao_transport") from exc

    async def _read_pcm(self, response: httpx.Response, deadline: float) -> bytes:
        max_bytes = int(self._config.voice_max_seconds * SAMPLE_RATE) * 2
        line_limit = 4 * ((max_bytes + 2) // 3) + 4096
        pcm = bytearray()
        finished = False
        async for line in _records(response, line_limit, deadline):
            try:
                record = json.loads(line)
            except (ValueError, RecursionError) as exc:
                raise TtsError("tts_doubao_protocol") from exc
            if finished or not isinstance(record, dict) or type(record.get("code")) is not int:
                raise TtsError("tts_doubao_protocol")
            code = record["code"]
            if code not in (0, 20000000):
                raise _service_error(code, record.get("message"))
            data = record.get("data")
            if data is not None:
                if not isinstance(data, str):
                    raise TtsError("tts_doubao_protocol")
                try:
                    part = base64.b64decode(data, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise TtsError("tts_doubao_protocol") from exc
                if len(pcm) + len(part) > max_bytes:
                    raise TtsError("tts_doubao_audio_too_long")
                pcm.extend(part)
            finished = code == 20000000
        if not finished:
            raise TtsError("tts_doubao_incomplete")
        return bytes(pcm)
