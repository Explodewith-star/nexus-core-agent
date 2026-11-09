"""语音转写客户端（硅基流动 SenseVoice）。

为什么放通道侧而不是平台：解码 SILK 需要 Node + 本地文件，那是通道的能力；
平台只该看到"这条语音说了什么"。所以通道把音频转成文本后作为普通文本段上报，
平台无需新增媒体类型，也不需要为音频再开一套上传/TTL。

代价（已记入文档）：这一步的 ASR 花费目前记在通道日志里，**不进平台的
`chat_actions.cost_micro_usd` 账本**。真要并账，得把音频上传接口做出来。
"""

from __future__ import annotations

import httpx

DEFAULT_MODEL = "FunAudioLLM/SenseVoiceSmall"
#: 转写结果上限。60 秒语音正常也就几十字，超过这个长度基本是模型跑飞。
MAX_TRANSCRIPT_CHARS = 300


class AsrError(RuntimeError):
    def __init__(self, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class SiliconFlowAsr:
    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api.siliconflow.cn/v1",
        model: str = DEFAULT_MODEL,
        timeout_seconds: float = 45.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._key = api_key
        self._url = base_url.rstrip("/") + "/audio/transcriptions"
        self._model = model
        self._timeout = timeout_seconds
        self._client = client

    def transcribe(self, wav: bytes) -> str:
        """返回去掉首尾空白的转写文本；失败抛 :class:`AsrError`。"""
        if not wav:
            raise AsrError("asr_audio_empty")
        headers = {"Authorization": f"Bearer {self._key}"}
        files = {"file": ("voice.wav", wav, "audio/wav")}
        data = {"model": self._model}
        try:
            if self._client is not None:
                response = self._client.post(self._url, headers=headers, files=files, data=data)
            else:
                response = httpx.post(
                    self._url, headers=headers, files=files, data=data, timeout=self._timeout
                )
        except httpx.HTTPError as exc:
            # 网络类失败是可重试的：语音消息不该因为一次抖动就被永久判成"听不到"。
            raise AsrError("asr_unavailable", retryable=True) from exc
        if response.status_code >= 400:
            # 402（额度不足）/401（Key 错）/422（格式不支持）重试一万次也不会好。
            retryable = response.status_code in {429, 500, 502, 503, 504}
            raise AsrError(f"asr_http_{response.status_code}", retryable=retryable)
        try:
            payload = response.json()
        except ValueError:
            raise AsrError("asr_response_invalid") from None
        text = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(text, str):
            raise AsrError("asr_response_invalid")
        return " ".join(text.split())[:MAX_TRANSCRIPT_CHARS]
