"""视频消息的封面帧读取（只读本地缓存，不依赖媒体密钥）。

微信把视频消息的封面存成明文 jpg：``msg/video/<YYYY-MM>/<id>_thumb.jpg``，
``<id>`` 是 ``packed_info`` 里那个 32 位十六进制。实测 7/7 条视频消息都能命中
（见方案文档 §39）。

**为什么用封面而不是抽帧**：原视频 ``<id>.mp4`` 只有用户点开过才下载，实测本机
18 个视频文件里 0 个 mp4、全是封面。封面虽然只有一帧，但"看见这一幕"和
"只看到 `[视频]`"是两种完全不同的体验；而且封面是明文 jpg，**不需要 DPAPI
密钥**，微信重启也不会失效。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from nexus_channel_wechat.media_codec import (
    MAX_BYTES,
    MAX_FRAMES,
    ImageDecodeError,
    decode_frames_isolated,
)
from nexus_channel_wechat.message_payload import MetadataTooLargeError, decode_bounded_text
from nexus_channel_wechat.messages import RawMessage

#: 视频 id 在 ``packed_info`` 里的形态：protobuf 明文里夹着 32 位 ASCII 十六进制。
_VIDEO_ID = re.compile(rb"(?<![0-9a-fA-F])([0-9a-fA-F]{32})(?![0-9a-fA-F])")

#: 跨月回退的上限。封面按**视频落盘月份**分目录，与消息时间可能差一两个月
#: （跨月那几天里的视频），所以不能只拼消息当月。
_MAX_MONTH_BACKOFF = 3


def _candidate_directories(account_root: Path, create_time: int) -> list[Path]:
    base = account_root / "msg" / "video"
    try:
        stamp = datetime.fromtimestamp(create_time, ZoneInfo("Asia/Shanghai"))
    except (OverflowError, OSError, ValueError):
        return [base]
    directories: list[Path] = []
    year, month = stamp.year, stamp.month
    for _ in range(_MAX_MONTH_BACKOFF + 1):
        directories.append(base / f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    directories.append(base)
    return directories


class LocalVideoThumbnailReader:
    """按消息行里的视频 id 找封面 jpg，返回 1 帧规范化 PNG。"""

    def __init__(
        self,
        *,
        decode: Callable[[bytes], tuple[bytes, ...]] = decode_frames_isolated,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._decode = decode
        self._sleep = sleep

    def __call__(self, db: Any, raw: RawMessage) -> tuple[bytes, ...]:
        if not raw.source_shard or not re.fullmatch(r"[A-Za-z0-9_.@-]+", raw.chat_id):
            raise ImageDecodeError("image_source_invalid")
        rows = db.get_message_rows_for_media(raw.chat_id, raw.local_id)
        candidates = [
            row
            for row in rows
            if row.get("local_id") == raw.local_id
            and row.get("local_type") == 43
            and row.get("create_time") == raw.create_time
        ]
        if not candidates:
            raise ImageDecodeError("image_source_missing")
        if len(candidates) != 1:
            raise ImageDecodeError("image_source_ambiguous")
        identifier = _video_identifier(candidates[0])
        account_root = Path(db.account_dir).resolve()
        for attempt in range(2):
            for directory in _candidate_directories(account_root, raw.create_time):
                path = directory / f"{identifier}_thumb.jpg"
                if not path.is_file():
                    continue
                if any(item.is_symlink() or item.is_junction() for item in (path, *path.parents)):
                    raise ImageDecodeError("image_path_invalid")
                if not path.resolve().is_relative_to(account_root):
                    raise ImageDecodeError("image_path_invalid")
                with path.open("rb") as file:
                    data = file.read(MAX_BYTES + 1)
                if not data or len(data) > MAX_BYTES:
                    raise ImageDecodeError("image_size_invalid")
                return self._decode(data)[:MAX_FRAMES]
            if attempt == 0:
                self._sleep(0.25)
        raise ImageDecodeError("image_not_available_locally")


def _video_identifier(row: dict[str, Any]) -> str:
    """从 ``packed_info`` 里取视频 id；必要时先做一次有界解压。"""
    for field in ("packed_info", "content"):
        blob = row.get(field)
        raw = _as_bytes(blob)
        if not raw:
            continue
        match = _VIDEO_ID.search(raw)
        if match:
            return match.group(1).decode("ascii").lower()
        try:
            decoded = decode_bounded_text(raw, max_bytes=64 * 1024).encode("utf-8", "replace")
        except (MetadataTooLargeError, ValueError, UnicodeError):
            continue
        match = _VIDEO_ID.search(decoded)
        if match:
            return match.group(1).decode("ascii").lower()
    raise ImageDecodeError("video_identifier_missing")


def _as_bytes(blob: Any) -> bytes:
    if isinstance(blob, bytes):
        return blob
    if isinstance(blob, str):
        return blob.encode("utf-8", "replace")
    return b""
