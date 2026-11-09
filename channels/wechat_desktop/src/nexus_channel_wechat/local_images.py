"""Exact message-to-file resolution, without UI or vendor media fallbacks."""

from __future__ import annotations

import hashlib
import re
import struct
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
    decrypt_image,
)
from nexus_channel_wechat.media_keys import KeyScope, MediaKeyError, MediaKeyStore
from nexus_channel_wechat.media_setup import running_client_identity
from nexus_channel_wechat.messages import RawMessage

#: `.dat` 在前：实测 23 对同源文件里 14 对两者**逐字节相同**；8 对不同当中
#: 动图的动作只在 `.dat`（4 对），另有 2 对是 `_h.dat` 本身读不了
#: （9.7 MB 超上限、3.4 MB 是 MPO/JPEG 变体被格式门禁拒）。
#: 因此先读 `.dat`，`_h.dat` 只在"`.dat` 不是动图且更大更清晰"时被选中。
#: `_t.dat` 是**缩略图**（约 160px），排最后：实测被引用的那张图（`:14326` ->
#: 本地行 `:14315`）本机只有缩略图，原图没下载——不认这个后缀就等于"看不懂对方
#: 引用的是哪张图"，而看得清不如看得见。
_SUFFIXES = (".dat", "_h.dat", "_t.dat")

#: 按 svrid 反查被引用图片时扫描的行数上限（实测 400 行足够覆盖近期引用）。
_SERVER_LOOKUP_ROWS = 500


def _pixel_area(png: bytes) -> int:
    """从规范化 PNG 的 IHDR 取像素数，不重新解码。"""
    if len(png) < 24 or not png.startswith(b"\x89PNG\r\n\x1a\n"):
        return 0
    width, height = struct.unpack_from(">II", png, 16)
    return int(width) * int(height)


class LocalImageReader:
    def __init__(
        self,
        store: MediaKeyStore,
        scope: KeyScope,
        *,
        decode: Callable[[bytes], tuple[bytes, ...]] = decode_frames_isolated,
        sleep: Callable[[float], None] = time.sleep,
        identity: Callable[[], tuple[str, str]] = running_client_identity,
    ) -> None:
        self._store = store
        self._scope = scope
        self._decode = decode
        self._sleep = sleep
        self._identity = identity

    def __call__(self, db: Any, raw: RawMessage) -> tuple[bytes, ...]:
        if not raw.source_shard or not re.fullmatch(r"[A-Za-z0-9_.@-]+", raw.chat_id):
            raise ImageDecodeError("image_source_invalid")
        self._check_identity(db)
        keys = self._store.load(self._scope)
        rows = db.get_message_rows_for_media(raw.chat_id, raw.local_id)
        candidates = [
            row
            for row in rows
            if row.get("local_id") == raw.local_id
            and row.get("local_type") == 3
            and row.get("create_time") == raw.create_time
        ]
        if not candidates:
            raise ImageDecodeError("image_source_missing")
        if len(candidates) != 1:
            raise ImageDecodeError("image_source_ambiguous")
        return self._read_files(
            db, raw.chat_id, raw.create_time, self._identifier(candidates[0]), keys
        )

    def read_by_server_id(
        self, db: Any, server_id: str, *, chat_id: str, create_time: int = 0
    ) -> tuple[bytes, ...]:
        """**被引用**的那张图片：只能靠 ``svrid`` 找回来。

        实测（引用图片 ``:14326``）：refermsg 里的 ``<svrid>`` 就是本地图片行的
        ``server_id``，命中 ``:14315``。反过来行不通——消息正文里的 ``md5``
        **不是**文件名（同会话 400 行正文 md5 与 `Img/` 目录 0 命中），
        所以引用的图片不能像表情那样按 md5 直接定位。
        """
        if not re.fullmatch(r"[0-9]+", server_id or ""):
            raise ImageDecodeError("image_source_invalid")
        if not re.fullmatch(r"[A-Za-z0-9_.@-]+", chat_id):
            raise ImageDecodeError("image_source_invalid")
        self._check_identity(db)
        rows = [
            row
            for row in db.get_image_rows(chat_id, limit=_SERVER_LOOKUP_ROWS)
            if str(row.get("server_id") or "") == server_id
        ]
        if not rows:
            raise ImageDecodeError("image_source_missing")
        # 同一条消息在不同分片可能各有一行；内容必须唯一，不做猜测。
        if len({row.get("local_id") for row in rows}) != 1:
            raise ImageDecodeError("image_source_ambiguous")
        row = rows[0]
        keys = self._store.load(self._scope)
        row_time = int(row.get("create_time") or create_time or 0)
        return self._read_files(db, chat_id, row_time, self._identifier(row), keys)

    def _check_identity(self, db: Any) -> None:
        if str(db.wxid) != self._scope.account:
            raise MediaKeyError("media_key_account_mismatch")
        if self._identity() != (self._scope.version, self._scope.session):
            raise MediaKeyError("media_key_client_session_mismatch")

    @staticmethod
    def _identifier(row: dict[str, Any]) -> str:
        matches: set[str] = set()
        for field in ("packed_info", "content"):
            blob = row.get(field)
            if isinstance(blob, bytes):
                matches.update(
                    match.decode("ascii").lower()
                    for match in re.findall(
                        rb"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])", blob
                    )
                )
            if matches:
                break
        if len(matches) != 1:
            raise ImageDecodeError("image_identifier_ambiguous")
        return matches.pop()

    def _read_files(
        self, db: Any, chat_id: str, create_time: int, identifier: str, keys: Any
    ) -> tuple[bytes, ...]:
        month = datetime.fromtimestamp(create_time, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
        account_root = Path(db.account_dir).resolve()
        directory = (
            account_root
            / "msg"
            / "attach"
            / hashlib.md5(chat_id.encode(), usedforsecurity=False).hexdigest()
            / month
            / "Img"
        )
        if not directory.resolve().is_relative_to(account_root):
            raise ImageDecodeError("image_path_invalid")
        # Only retry absent files. Wrong keys, malformed media and decode limits never retry.
        failure: ImageDecodeError | None = None
        for attempt in range(3):
            best: tuple[bytes, ...] | None = None
            best_area = -1
            saw_file = False
            for suffix in _SUFFIXES:
                path = directory / (identifier + suffix)
                if not path.is_file():
                    continue
                saw_file = True
                if any(item.is_symlink() or item.is_junction() for item in (path, *path.parents)):
                    raise ImageDecodeError("image_path_invalid")
                with path.open("rb") as file:
                    data = file.read(MAX_BYTES + 1)
                try:
                    frames = tuple(self._decode(decrypt_image(data, keys))[:MAX_FRAMES])
                except ImageDecodeError as error:
                    failure = failure or error
                    continue
                # 动图优先：静态副本再清晰也不该取代"这条消息本来在动"。
                if len(frames) > 1:
                    return frames
                area = _pixel_area(frames[0])
                if area > best_area:
                    best, best_area = frames, area
            if best is not None:
                return best
            if saw_file:
                raise failure or ImageDecodeError("image_decode_failed")
            if attempt < 2:
                self._sleep(0.25)
        raise failure or ImageDecodeError("image_not_available_locally")
