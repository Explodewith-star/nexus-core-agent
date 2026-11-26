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
    MAX_FRAMES,
    ImageDecodeError,
    decode_frames_isolated,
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

#: 收藏表情（`emoticon.db` 的 `kNonStoreEmoticonTable`）在本地按 md5 前两位分桶存放。
#: 实测 8/8 收藏项满足 `Persist/<md5[:2]>/<md5>`，缩略图是同名 `.thumb`。
#: 直接按桶定位而不是遍历：遍历根目录只能看到 `00`、`01` 这些桶名，永远找不到文件。
_PERSIST_BUCKETS = ("Persist", "Thumb")


def _safe_existing_file(path: Path, account_root: Path) -> bool:
    """文件存在、不是链接、且确实落在账号目录内。"""
    if any(item.is_symlink() or item.is_junction() for item in (path, *path.parents)):
        raise ImageDecodeError("image_path_invalid")
    if not path.is_file():
        return False
    if not path.resolve().is_relative_to(account_root):
        raise ImageDecodeError("image_path_invalid")
    return True


#: 缓存月份目录上限。`cache/<YYYY-MM>/Emoticon/<md5[:2]>/<md5>` 是"最近用过／
#: 收到过"的表情落点，实测用户刚发的表情就在这里；而它的月份按**缓存时间**分，
#: 不是消息时间，所以只拼消息当月会漏，必须允许跨月但有界地找。
_MAX_CACHE_MONTHS = 36


def _cache_month_paths(account_root: Path, identifier: str) -> list[Path]:
    """在 `cache/*/Emoticon/<bucket>/<md5>` 里按文件名精确查找，跨月但有界。"""
    bucket = identifier[:2].lower()
    cache_root = account_root / "cache"
    if not cache_root.is_dir():
        return []
    candidates: list[Path] = []
    seen = 0
    try:
        with os.scandir(cache_root) as months:
            for month in months:
                seen += 1
                if seen > _MAX_CACHE_MONTHS:
                    break
                if not month.is_dir(follow_symlinks=False):
                    continue
                path = Path(month.path) / "Emoticon" / bucket / identifier
                if path.is_file():
                    candidates.append(path)
    except OSError:
        raise ImageDecodeError("sticker_cache_unavailable") from None
    return candidates


def _hashed_bucket_tiers(account_root: Path, identifier: str) -> tuple[list[Path], ...]:
    """按 md5 分桶拼出各优先级候选；只做常数级目录访问，不整树遍历。

    层级而不是平铺列表：`Persist` 是收藏原图，`cache/` 是最近缓存的原图，
    `Thumb` 只是 160px 缩略图。它们**不是同一份内容的副本**（实测原图 850×850、
    缩略图 160×160），平铺后一起解码会被判成"多候选歧义"，把可读的表情全部误拒。
    所以只取第一个有文件的层级。
    """
    bucket = identifier[:2].lower()
    base = account_root / "business" / "emoticon"
    return (
        [base / "Persist" / bucket / identifier],
        _cache_month_paths(account_root, identifier),
        [base / "Thumb" / bucket / f"{identifier}.thumb"],
    )


def _favorited_sticker_paths(account_root: Path, identifier: str) -> list[Path]:
    """返回第一个非空层级；全都没有则返回空列表（交由会话缓存兜底）。"""
    for tier in _hashed_bucket_tiers(account_root, identifier):
        existing = [path for path in tier if _safe_existing_file(path, account_root)]
        if existing:
            return existing
    return []


def sticker_md5_from_row(row: dict[str, Any], *, group_sender_id: str | None = None) -> str:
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
        decode: Callable[[bytes], tuple[bytes, ...]] = decode_frames_isolated,
        identity: Callable[[], tuple[str, str]] = running_client_identity,
    ) -> None:
        self._store = store
        self._scope = scope
        self._decode = decode
        self._identity = identity

    def __call__(self, db: Any, raw: RawMessage) -> tuple[bytes, ...]:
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

        identifier = sticker_md5_from_row(
            matching[0],
            group_sender_id=raw.sender_id if raw.is_group else None,
        )
        account_root = Path(db.account_dir).resolve()
        candidates = _favorited_sticker_paths(account_root, identifier)
        # 收藏表情命中就不必再看会话缓存：两者是同一个对象，桶里的是完整素材。
        if not candidates:
            candidates = self._session_cache_candidates(account_root, raw, identifier)
        return self._decode_candidates(candidates, keys, account_root)

    def read_quoted(
        self,
        db: Any,
        identifier: str,
        *,
        chat_id: str,
        create_time: int,
    ) -> tuple[bytes, ...]:
        """读取**被引用**的那条表情。

        引用消息自己的行里没有 md5，md5 在被引用内容的 XML 里（见
        ``source._quoted_media``）。所以这里绕开"查消息行"，直接用 md5 定位——
        查找顺序与普通表情完全一致：收藏桶 -> 会话缓存 -> 缩略图。
        """
        if not _MD5.fullmatch(identifier):
            raise ImageDecodeError("sticker_identifier_invalid")
        scope = self._scope
        if str(db.wxid) != scope.account:
            raise MediaKeyError("media_key_account_mismatch")
        if self._identity() != (scope.version, scope.session):
            raise MediaKeyError("media_key_client_session_mismatch")
        keys = self._store.load(scope)
        account_root = Path(db.account_dir).resolve()
        candidates = _favorited_sticker_paths(account_root, identifier.lower())
        if not candidates:
            proxy = RawMessage(
                chat_id=chat_id,
                chat_name="",
                is_group=chat_id.endswith("@chatroom"),
                sender_id="",
                sender_name="",
                local_id=0,
                create_time=create_time,
                msg_type="动画表情",
            )
            candidates = self._session_cache_candidates(account_root, proxy, identifier.lower())
        return self._decode_candidates(candidates, keys, account_root)

    def _decode_candidates(
        self, candidates: list[Path], keys: Any, account_root: Path
    ) -> tuple[bytes, ...]:
        if not candidates:
            raise ImageDecodeError("image_not_available_locally")

        decoded: dict[tuple[str, ...], tuple[bytes, ...]] = {}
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
                frames = self._decode(decrypt_sticker(data, keys))[:MAX_FRAMES]
            except ImageDecodeError as error:
                failures.append(error)
                continue
            # 同层级的多份副本必须**逐帧**一致，否则说明定位到了不同的表情。
            decoded[tuple(hashlib.sha256(frame).hexdigest() for frame in frames)] = frames

        if not decoded:
            if failures and len({str(error) for error in failures}) == 1:
                raise failures[0]
            raise ImageDecodeError("sticker_decode_failed")
        if len(decoded) != 1:
            raise ImageDecodeError("image_identifier_ambiguous")
        return next(iter(decoded.values()))

    def _session_cache_candidates(
        self, account_root: Path, raw: RawMessage, identifier: str
    ) -> list[Path]:
        """会话级表情缓存：别人发来、微信已下载的表情会落在当月 `Emoticon` 目录。

        这里只能扫目录（命名规则未验证），所以保持有界：条目数、候选数都封顶。
        该目录不存在是常态（未收藏又没下载的表情就是没有本地文件），不报错。
        """
        month = datetime.fromtimestamp(raw.create_time, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
        directory = (
            account_root
            / "msg"
            / "attach"
            / hashlib.md5(raw.chat_id.encode(), usedforsecurity=False).hexdigest()
            / month
            / "Emoticon"
        )
        if any(item.is_symlink() or item.is_junction() for item in (directory, *directory.parents)):
            raise ImageDecodeError("image_path_invalid")
        if not directory.is_dir():
            return []
        pattern = re.compile(rf"(?<![0-9a-f]){re.escape(identifier)}(?![0-9a-f])", re.IGNORECASE)
        candidates: list[Path] = []
        entries_seen = 0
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
        return candidates
