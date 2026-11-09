"""语音消息转写：本地 SILK -> WAV -> ASR 文本。

对应 `local_images.py` 的角色，但语音**不需要媒体密钥**：`VoiceInfo.voice_data`
本来就是明文 SILK（实测 3,794 字节，头 `\\x02#!SILK_V3`）。

失败方向统一往"降级"走：任何一步失败都返回空串，由调用方保留 `[语音]` 占位。
一条语音听不懂，不该让这条消息整条丢掉——它后面可能还跟着一句文字。
"""

from __future__ import annotations

import logging
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from nexus_channel_wechat.asr import AsrError
from nexus_channel_wechat.messages import RawMessage
from nexus_channel_wechat.silk import SilkDecodeError, silk_to_wav

LOGGER = logging.getLogger("nexus.channel.wechat.voice")


class LocalVoiceTranscriber:
    """把一条语音消息转成文本；失败返回空串。"""

    def __init__(
        self,
        *,
        download: Callable[[Any, RawMessage], bytes | None],
        transcribe: Callable[[bytes], str],
        media_factory: Callable[[Any], Any],
    ) -> None:
        self._download = download
        self._transcribe = transcribe
        self._media_factory = media_factory

    def __call__(self, db: Any, raw: RawMessage) -> str:
        if not raw.source_shard or not re.fullmatch(r"[A-Za-z0-9_.@-]+", raw.chat_id):
            return ""
        try:
            status = self._media_factory(db).voice_status(raw.chat_id, raw.local_id)
        except Exception as exc:  # 状态查询失败不等于没有语音，继续尝试下载
            LOGGER.warning("voice.status_failed message_id=%s error=%s", raw.local_id, exc)
            status = {}
        if isinstance(status, dict) and status.get("available") is False:
            LOGGER.info(
                "voice.unavailable message_id=%s reason=%s", raw.local_id, status.get("reason")
            )
            return ""
        try:
            silk = self._download(db, raw)
        except Exception as exc:
            LOGGER.warning(
                "voice.download_failed message_id=%s error_type=%s",
                raw.local_id,
                type(exc).__name__,
            )
            return ""
        if not silk:
            return ""
        try:
            wav = silk_to_wav(silk)
        except SilkDecodeError as exc:
            LOGGER.warning("voice.decode_failed message_id=%s code=%s", raw.local_id, exc.code)
            return ""
        try:
            text = self._transcribe(wav)
        except AsrError as exc:
            LOGGER.warning(
                "voice.asr_failed message_id=%s code=%s retryable=%s",
                raw.local_id,
                exc.code,
                exc.retryable,
            )
            return ""
        if text:
            LOGGER.info("voice.transcribed message_id=%s chars=%d", raw.local_id, len(text))
        return text


def download_voice_bytes(
    db: Any, raw: RawMessage, *, media_factory: Callable[[Any], Any]
) -> bytes | None:
    """取原始 SILK 字节。``download_voice`` 只落盘，这里读回并清理。

    **临时文件必须清**：语音是明文，留在 %TEMP% 里等于把用户的声音随手写进磁盘。
    """
    media = media_factory(db)
    with tempfile.TemporaryDirectory(prefix="nexus-voice-") as workdir:
        path = media.download_voice(
            raw.chat_id,
            raw.local_id,
            save_dir=workdir,
            shard=raw.source_shard,
        )
        if not path:
            return None
        file = Path(path)
        if not file.is_file():
            return None
        return file.read_bytes()
