"""Bounded local cache reads for native WeChat sticker messages."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError
from zoneinfo import ZoneInfo

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring

from nexus_channel_wechat.media_codec import (
    MAX_BYTES,
    ImageDecodeError,
    decode_isolated,
    decrypt_sticker,
)
from nexus_channel_wechat.media_keys import KeyScope, MediaKeyError, MediaKeyStore
from nexus_channel_wechat.media_setup import running_client_identity
from nexus_channel_wechat.message_payload import (
    MetadataTooLargeError,
    decode_bounded_text,
    strip_group_sender_prefix,
)
from nexus_channel_wechat.messages import RawMessage

_MAX_STICKER_METADATA_BYTES = 64 * 1024
_MAX_CACHE_ENTRIES = 1024
_MAX_CANDIDATES = 8
_MD5 = re.compile(r"[0-9a-f]{32}\Z", re.IGNORECASE)


def _sticker_md5(row: dict[str, Any], *, group_sender_id: str | None = None) -> str:
    identifiers: set[str] = set()
    for field in ("content", "source"):
        value = row.get(field)
        if not isinstance(value, (str, bytes)):
            continue
        try:
            payload = decode_bounded_text(value, max_bytes=_MAX_STICKER_METADATA_BYTES)
        except MetadataTooLargeError:
            raise ImageDecodeError("sticker_metadata_too_large") from None
        except (ValueError, UnicodeError):
            continue
        if field == "content" and group_sender_id:
            payload = strip_group_sender_prefix(payload, group_sender_id)
        try:
            root = fromstring(payload)
        except (DefusedXmlException, ParseError, UnicodeError, ValueError):
            continue
        for element in root.iter():
            if element.tag.rsplit("}", 1)[-1].lower() != "emoji":
                continue
            value = element.attrib.get("md5", "")
            if not _MD5.fullmatch(value):
                raise ImageDecodeError("sticker_identifier_invalid")
            identifiers.add(value.lower())
    if len(identifiers) != 1:
        raise ImageDecodeError("sticker_identifier_ambiguous")
    return next(iter(identifiers))


class LocalStickerReader:
    def __init__(
        self,
        store: MediaKeyStore,
        scope: KeyScope,
        *,
        decode: Callable[[bytes], bytes] = decode_isolated,
        identity: Callable[[], tuple[str, str]] = running_client_identity,
    ) -> None:
        self._store = store
        self._scope = scope
        self._decode = decode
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
        matching = [
            row
            for row in rows
            if row.get("local_id") == raw.local_id
            and row.get("local_type") == 47
            and row.get("create_time") == raw.create_time
        ]
        if not matching:
            raise ImageDecodeError("image_source_missing")
        if len(matching) != 1:
            raise ImageDecodeError("image_source_ambiguous")

        identifier = _sticker_md5(
            matching[0],
            group_sender_id=raw.sender_id if raw.is_group else None,
        )
        account_root = Path(db.account_dir).resolve()
        month = datetime.fromtimestamp(raw.create_time, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
        roots = (
            account_root
            / "msg"
            / "attach"
            / hashlib.md5(raw.chat_id.encode(), usedforsecurity=False).hexdigest()
            / month
            / "Emoticon",
            account_root / "business" / "emoticon",
        )
        pattern = re.compile(rf"(?<![0-9a-f]){re.escape(identifier)}(?![0-9a-f])", re.IGNORECASE)
        candidates: list[Path] = []
        entries_seen = 0
        for directory in roots:
            if any(
                item.is_symlink() or item.is_junction() for item in (directory, *directory.parents)
            ):
                raise ImageDecodeError("image_path_invalid")
            if not directory.is_dir():
                continue
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        entries_seen += 1
                        if entries_seen > _MAX_CACHE_ENTRIES:
                            raise ImageDecodeError("sticker_cache_index_limit")
                        if entry.is_file(follow_symlinks=False) and pattern.search(entry.name):
                            candidates.append(Path(entry.path))
                            if len(candidates) > _MAX_CANDIDATES:
                                raise ImageDecodeError("image_identifier_ambiguous")
            except OSError:
                raise ImageDecodeError("sticker_cache_unavailable") from None
        if not candidates:
            raise ImageDecodeError("image_not_available_locally")

        decoded: dict[str, bytes] = {}
        failures: list[ImageDecodeError] = []
        for path in candidates:
            if any(item.is_symlink() or item.is_junction() for item in (path, *path.parents)):
                raise ImageDecodeError("image_path_invalid")
            if not path.resolve().is_relative_to(account_root):
                raise ImageDecodeError("image_path_invalid")
            try:
                with path.open("rb") as file:
                    data = file.read(MAX_BYTES + 1)
            except OSError:
                raise ImageDecodeError("sticker_cache_unavailable") from None
            try:
                if not data or len(data) > MAX_BYTES:
                    raise ImageDecodeError("image_size_invalid")
                normalized = self._decode(decrypt_sticker(data, keys))
            except ImageDecodeError as error:
                failures.append(error)
                continue
            digest = hashlib.sha256(normalized).hexdigest()
            decoded[digest] = normalized

        if not decoded:
            if failures and len({str(error) for error in failures}) == 1:
                raise failures[0]
            raise ImageDecodeError("sticker_decode_failed")
        if len(decoded) != 1:
            raise ImageDecodeError("image_identifier_ambiguous")
        return next(iter(decoded.values()))
