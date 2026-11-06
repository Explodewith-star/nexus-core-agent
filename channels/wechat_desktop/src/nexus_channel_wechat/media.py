from __future__ import annotations

import logging
import sqlite3
import struct
from collections.abc import Callable
from typing import Any

import httpx

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.mapper import to_canonical_event
from nexus_channel_wechat.media_codec import ImageDecodeError
from nexus_channel_wechat.media_keys import MediaKeyError
from nexus_channel_wechat.messages import RawMessage

LOGGER = logging.getLogger("nexus.channel.wechat.media")
_IMAGES = frozenset({"image", "图片", "3"})
_STICKERS = frozenset({"emoji", "动画表情", "表情", "47"})


class DeferredMediaError(RuntimeError):
    def __init__(self, code: str, fallback_event: dict[str, Any]) -> None:
        super().__init__(code)
        self.code = code
        self.fallback_event = fallback_event


class ImageEventMapper:
    def __init__(
        self,
        *,
        config: ChannelConfig,
        read: Callable[[RawMessage], bytes] | None,
        read_sticker: Callable[[RawMessage], bytes] | None = None,
        upload: Callable[[dict[str, Any], bytes], dict[str, Any]] | None,
        defer_missing_local: bool = False,
    ) -> None:
        self._config = config
        self._read = read
        self._read_sticker = read_sticker
        self._upload = upload
        self._defer_missing_local = defer_missing_local

    @staticmethod
    def _unavailable(
        event: dict[str, Any],
        *,
        message_id: str,
        code: str,
        text: str,
        error_type: str = "not_attempted",
        log_warning: bool = True,
    ) -> dict[str, Any]:
        if log_warning:
            LOGGER.warning(
                "image.unavailable message_id=%s code=%s error_type=%s",
                message_id,
                code,
                error_type,
            )
        event["content_parts"] = [
            {"type": "system", "event": "media.image_unavailable", "text": text},
            {"type": "text", "text": "[图片读取失败]"},
        ]
        return event

    def __call__(self, raw: RawMessage) -> dict[str, Any]:
        event = to_canonical_event(raw, config=self._config)
        if raw.msg_type not in _IMAGES | _STICKERS or raw.sender_id == self._config.self_wxid:
            return event
        message_id = event["message"]["message_id"]
        is_sticker = raw.msg_type in _STICKERS
        if not self._config.vision_enabled:
            return self._unavailable(
                event,
                message_id=message_id,
                code="vision_disabled",
                text=(
                    "表情识别目前未启用；这条消息只包含微信原生表情标记。"
                    if is_sticker
                    else "图片识别目前未启用；这条消息只包含图片标记，没有图片内容。"
                ),
            )
        if raw.chat_id not in self._config.whitelist:
            return self._unavailable(
                event,
                message_id=message_id,
                code="vision_chat_not_allowlisted",
                text="此会话未获准进行图片识别；图片不会发送给模型。",
            )
        if is_sticker and self._read_sticker is None:
            return self._unavailable(
                event,
                message_id=message_id,
                code="sticker_reader_not_ready",
                text="收到的是微信原生表情标记，但本地表情读取器尚未就绪。",
            )
        try:
            read = self._read_sticker if is_sticker else self._read
            if read is None or self._upload is None:
                raise ValueError("image_reader_not_ready")
            data = read(raw)
            if not data or len(data) > 8 * 1024 * 1024:
                raise ValueError("image_size_invalid")
            part = self._upload(event, data)
            if is_sticker:
                part = {**part, "is_sticker": True}
        except (
            OSError,
            ValueError,
            RuntimeError,
            sqlite3.Error,
            struct.error,
            httpx.HTTPError,
        ) as exc:
            if (
                self._defer_missing_local
                and isinstance(exc, ImageDecodeError)
                and str(exc) == "image_not_available_locally"
            ):
                fallback = self._unavailable(
                    event,
                    message_id=message_id,
                    code=str(exc),
                    text="这张图片暂时没读到，请检查通道日志中的错误码。",
                    error_type=type(exc).__name__,
                    log_warning=False,
                )
                raise DeferredMediaError(str(exc), fallback) from exc
            if isinstance(exc, (MediaKeyError, ImageDecodeError)):
                code = str(exc)
            elif isinstance(exc, httpx.HTTPStatusError):
                code = f"image_upload_http_{exc.response.status_code}"
            elif isinstance(exc, httpx.HTTPError):
                code = "image_upload_failed"
            else:
                code = "image_processing_failed"
            unavailable = (
                "图片处理暂时不可用，请稍后再试。"
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500
                else "图片读取尚未配置或密钥已失效，需要维护者重新初始化；可以先用文字告诉我。"
                if isinstance(exc, MediaKeyError)
                else (
                    "这张是动图，目前只能看静态图片，请换成截图发我。"
                    if isinstance(exc, ImageDecodeError)
                    and str(exc) == "image_animation_unsupported"
                    else (
                        f"图片上传被平台拒绝（HTTP {exc.response.status_code}），"
                        "请检查平台媒体配置。"
                        if isinstance(exc, httpx.HTTPStatusError)
                        else "这张图片暂时没读到，请检查通道日志中的错误码。"
                    )
                )
            )
            return self._unavailable(
                event,
                message_id=message_id,
                code=code,
                text=unavailable,
                error_type=type(exc).__name__,
            )
        else:
            event["content_parts"] = [part]
        return event
