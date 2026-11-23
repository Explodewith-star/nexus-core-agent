"""语音合成（硅基流动 CosyVoice2）：把一句话变成一段 WAV。

为什么放通道侧、而不是平台侧：语音在微信上不是「一段文本的另一种排版」，
而是**一个必须由这台机器上的客户端当场录下来的动作**。合成参数（音色、
语速）和「这台机器的声卡能不能把它送进微信」是同一件事，放在一起才可能
在出问题时一次看全。

代价（与语音转写同样，已记入文档）：这一步的 TTS 花费进通道日志，
不进平台的成本账本。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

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


class SiliconFlowTts:
    """OpenAI 兼容的 ``/audio/speech`` 客户端。"""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api.siliconflow.cn/v1",
        model: str = DEFAULT_MODEL,
        voice: str = DEFAULT_VOICE,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._key = api_key
        self._url = f"{base_url.rstrip('/')}/audio/speech"
        self._model = model
        self._voice = voice
        self._timeout = timeout_seconds
        self._client = httpx.Client(timeout=timeout_seconds)

    def close(self) -> None:
        self._client.close()

    def synthesize(self, text: str, *, speed: float = 1.0) -> TtsResult:
        body = (text or "").strip()
        if not body:
            raise TtsError("tts_text_empty")
        if len(body) > MAX_TTS_CHARS:
            body = body[:MAX_TTS_CHARS]
        payload = {
            "model": self._model,
            "input": body,
            "voice": self._voice,
            "response_format": "wav",
            "speed": speed,
        }
        headers = {"Authorization": f"Bearer {self._key}"}
        try:
            response = self._client.post(self._url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise TtsError("tts_unavailable", retryable=True) from exc

        if response.status_code == 200:
            content = response.content
            if not content[:4] == b"RIFF":
                raise TtsError("tts_response_invalid")
            return TtsResult(wav=content, model=self._model, voice=self._voice)

        # 402：账户余额不足。重试一万次也不会变好，必须判不可重试，
        # 否则日志被刷满、链路变慢，还掩盖真正原因（与 ASR 侧同一条口径）。
        if response.status_code == 402:
            raise TtsError("tts_insufficient_balance")
        if response.status_code in {408, 429} or response.status_code >= 500:
            raise TtsError(f"tts_http_{response.status_code}", retryable=True)
        LOGGER.warning(
            "tts.http_error status=%s body=%s",
            response.status_code,
            response.text[:200],
        )
        raise TtsError(f"tts_http_{response.status_code}")
