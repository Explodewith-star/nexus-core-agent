"""Exact message-to-file resolution, without UI or vendor media fallbacks."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from nexus_channel_wechat.media_codec import (
    MAX_BYTES,
    ImageDecodeError,
    decode_isolated,
    decrypt_image,
)
from nexus_channel_wechat.media_keys import KeyScope, MediaKeyError, MediaKeyStore
from nexus_channel_wechat.media_setup import running_client_identity
from nexus_channel_wechat.messages import RawMessage


class LocalImageReader:
    def __init__(
        self,
        store: MediaKeyStore,
        scope: KeyScope,
        *,
        decode: Callable[[bytes], bytes] = decode_isolated,
        sleep: Callable[[float], None] = time.sleep,
        identity: Callable[[], tuple[str, str]] = running_client_identity,
    ) -> None:
        self._store = store
        self._scope = scope
        self._decode = decode
        self._sleep = sleep
        self._identity = identity

    def __call__(self, db: Any, raw: RawMessage) -> bytes:
        if not raw.source_shard or not re.fullmatch(r"[A-Za-z0-9_.@-]+", raw.chat_id):
            raise ImageDecodeError("image_source_invalid")
        if str(db.wxid) != self._scope.account:
            raise MediaKeyError("media_key_account_mismatch")
        if self._identity() != (self._scope.version, self._scope.session):
            raise MediaKeyError("media_key_client_session_mismatch")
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
        row = candidates[0]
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
        identifier = matches.pop()
        month = datetime.fromtimestamp(raw.create_time, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
        account_root = Path(db.account_dir).resolve()
        directory = (
            account_root
            / "msg"
            / "attach"
            / hashlib.md5(raw.chat_id.encode(), usedforsecurity=False).hexdigest()
            / month
            / "Img"
        )
        if not directory.resolve().is_relative_to(account_root):
            raise ImageDecodeError("image_path_invalid")
        # Only retry absent files. Wrong keys, malformed media and decode limits never retry.
        for attempt in range(3):
            for suffix in ("_h.dat", ".dat"):
                path = directory / (identifier + suffix)
                if path.is_file():
                    if any(
                        item.is_symlink() or item.is_junction() for item in (path, *path.parents)
                    ):
                        raise ImageDecodeError("image_path_invalid")
                    with path.open("rb") as file:
                        data = file.read(MAX_BYTES + 1)
                    return self._decode(decrypt_image(data, keys))
            if attempt < 2:
                self._sleep(0.25)
        raise ImageDecodeError("image_not_available_locally")
