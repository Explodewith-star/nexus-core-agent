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


class ImageEventMapper:
    def __init__(
        self,
        *,
        config: ChannelConfig,
        read: Callable[[RawMessage], bytes] | None,
        upload: Callable[[dict[str, Any], bytes], dict[str, Any]] | None,
    ) -> None:
        self._config = config
        self._read = read
        self._upload = upload

    def __call__(self, raw: RawMessage) -> dict[str, Any]:
        event = to_canonical_event(raw, config=self._config)
        if (
            not self._config.vision_enabled
            or raw.msg_type not in _IMAGES | _STICKERS
            or raw.sender_id == self._config.self_wxid
        ):
            return event
        try:
            if raw.msg_type in _STICKERS:
                raise ValueError("native_sticker_not_supported")
            if self._read is None or self._upload is None:
                raise ValueError("image_reader_not_ready")
            data = self._read(raw)
            if not data or len(data) > 8 * 1024 * 1024:
                raise ValueError("image_size_invalid")
            part = self._upload(event, data)
        except (
            OSError,
            ValueError,
            RuntimeError,
            sqlite3.Error,
            struct.error,
            httpx.HTTPError,
        ) as exc:
            LOGGER.warning(
                "image.unavailable message_id=%s error_type=%s code=%s",
                event["message"]["message_id"],
                type(exc).__name__,
                str(exc)
                if isinstance(exc, (MediaKeyError, ImageDecodeError))
                else "image_read_failed",
            )
            unavailable = (
                "图片处理暂时不可用，请稍后再试。"
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500
                else "图片读取尚未配置或密钥已失效，需要维护者重新初始化；可以先用文字告诉我。"
                if isinstance(exc, MediaKeyError)
                else (
                    "这张是动图，目前只能看静态图片，请换成截图发我。"
                    if isinstance(exc, ImageDecodeError)
                    and str(exc) == "image_animation_unsupported"
                    else "这张图片暂时没读到，请稍后重新发送静态图片。"
                )
            )
            event["content_parts"] = [
                {
                    "type": "system",
                    "event": "media.image_unavailable",
                    "text": (
                        "这类微信表情目前不能直接读取，可以作为普通图片发给我。"
                        if raw.msg_type in _STICKERS
                        else unavailable
                    ),
                },
                {"type": "text", "text": "[图片读取失败]"},
            ]
        else:
            event["content_parts"] = [part]
        return event
