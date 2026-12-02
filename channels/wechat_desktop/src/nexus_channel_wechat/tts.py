"""语音合成（硅基流动 CosyVoice2）：把一句话变成一段 WAV。

为什么放通道侧、而不是平台侧：语音在微信上不是「一段文本的另一种排版」，
而是**一个必须由这台机器上的客户端当场录下来的动作**。合成参数（音色、
语速）和「这台机器的声卡能不能把它送进微信」是同一件事，放在一起才可能
在出问题时一次看全。

代价（与语音转写同样，已记入文档）：这一步的 TTS 花费进通道日志，
不进平台的成本账本。
"""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass
from pathlib import Path

import httpx

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.wav import WavError, parse_wav

LOGGER = logging.getLogger("nexus.channel.wechat.tts")

#: 硅基流动的 TTS 模型与音色。音色名必须带模型前缀（``模型:音色``）——
#: 只写 ``anna`` 会被拒（实测 400 ``Invalid voice``），这个格式是试出来的。
DEFAULT_MODEL = "FunAudioLLM/CosyVoice2-0.5B"
DEFAULT_VOICE = "FunAudioLLM/CosyVoice2-0.5B:anna"

#: 一句话的上限。超过这个长度本来就该发文字：语音里读不出来还贵。
MAX_TTS_CHARS = 120


class TtsError(Exception):
    """``code`` 是闭集机器码；``retryable`` 决定上层是重试还是直接降级文字。"""

    def __init__(self, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True, kw_only=True)
class TtsResult:
    wav: bytes
    model: str
    voice: str


class VivianTts:
    """Client for the warmed local Qwen process, with a budget for each reply."""

    def __init__(self, port: int, *, timeout_seconds: float) -> None:
        self._url = f"http://127.0.0.1:{port}/speech"
        self._client = httpx.Client(
            timeout=httpx.Timeout(min(timeout_seconds, 16.0), connect=0.5), trust_env=False
        )

    def close(self) -> None:
        self._client.close()

    def synthesize(self, text: str) -> TtsResult:
        try:
            response = self._client.post(self._url, json={"text": text})
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise TtsError("tts_vivian_unavailable") from exc
        if response.headers.get("content-type") != "audio/wav" or len(response.content) > 600_000:
            raise TtsError("tts_response_invalid")
        return TtsResult(wav=response.content, model="Qwen3-TTS CustomVoice 1.7B", voice="Vivian")


class SiliconFlowTts:
    """OpenAI 兼容的 ``/audio/speech`` 客户端。"""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api.siliconflow.cn/v1",
        model: str = DEFAULT_MODEL,
        voice: str = DEFAULT_VOICE,
        reference_wav: Path | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._key = api_key
        self._url = f"{base_url.rstrip('/')}/audio/speech"
        self._model = model
        self._voice = voice
        self._reference_wav = reference_wav
        self._timeout = timeout_seconds
        self._client = httpx.Client(timeout=timeout_seconds)

    @classmethod
    def from_config(cls, config: ChannelConfig) -> SiliconFlowTts:
        return cls(
            config.voice_tts_api_key,
            base_url=config.voice_tts_base_url,
            model=config.voice_tts_model,
            voice=config.voice_tts_voice,
            reference_wav=config.voice_tts_reference_wav,
            timeout_seconds=config.voice_tts_timeout_seconds,
        )

    @staticmethod
    def _reference(path: Path) -> dict[str, str]:
        # 只把 PCM 帧和逐字稿送入 references，丢弃 WAV 的其他元数据。
        try:
            with path.open("rb") as stream:
                audio = stream.read(6 * 1024 * 1024 + 1)
            info = parse_wav(audio)
            with path.with_suffix(".txt").open(encoding="utf-8-sig") as stream:
                transcript = stream.read(4097)
        except (OSError, UnicodeError, WavError) as exc:
            raise TtsError("tts_reference_invalid") from exc
        if (
            len(audio) > 6 * 1024 * 1024
            or not 0 < info.seconds < 30
            or len(info.data) % info.frame_bytes
            or len(transcript) > 4096
            or not transcript.strip()
        ):
            raise TtsError("tts_reference_invalid")
        encoded = base64.b64encode(info.to_wav()).decode("ascii")
        return {"audio": f"data:audio/wav;base64,{encoded}", "text": transcript.strip()}

    def close(self) -> None:
        self._client.close()

    def synthesize(self, text: str, *, speed: float = 1.0) -> TtsResult:
        body = (text or "").strip()
        if not body:
            raise TtsError("tts_text_empty")
        if len(body) > MAX_TTS_CHARS:
            body = body[:MAX_TTS_CHARS]
        payload: dict[str, object] = {
            "model": self._model,
            "input": body,
            "response_format": "wav",
            "speed": speed,
        }
        if self._reference_wav is None:
            payload["voice"] = self._voice
            voice_label = self._voice
        else:
            payload["references"] = [self._reference(self._reference_wav)]
            voice_label = self._reference_wav.stem
        headers = {"Authorization": f"Bearer {self._key}"}
        try:
            response = self._client.post(self._url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise TtsError("tts_unavailable", retryable=True) from exc

        if response.status_code == 200:
            content = response.content
            if not content[:4] == b"RIFF":
                raise TtsError("tts_response_invalid")
            return TtsResult(wav=content, model=self._model, voice=voice_label)

        # 402：账户余额不足。重试一万次也不会变好，必须判不可重试，
        # 否则日志被刷满、链路变慢，还掩盖真正原因（与 ASR 侧同一条口径）。
        if response.status_code == 402:
            raise TtsError("tts_insufficient_balance")
        if response.status_code in {408, 429} or response.status_code >= 500:
            raise TtsError(f"tts_http_{response.status_code}", retryable=True)
        LOGGER.warning("tts.http_error status=%s", response.status_code)
        raise TtsError(f"tts_http_{response.status_code}")
