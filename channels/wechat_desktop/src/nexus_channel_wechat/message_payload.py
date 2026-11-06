from __future__ import annotations

import re
from io import BytesIO

import zstandard

_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_GROUP_SENDER_PREFIX = re.compile(r"\A(?P<sender>[A-Za-z0-9_\-@.]+):\r?\n")


class MetadataTooLargeError(ValueError):
    """Decoded XML metadata exceeds its configured byte limit."""


def decode_bounded_text(value: object, *, max_bytes: int) -> str:
    """Decode raw or Zstandard-compressed UTF-8 metadata within a byte limit."""
    if max_bytes <= 0:
        raise ValueError("max_bytes_must_be_positive")

    if isinstance(value, bytes):
        if len(value) > max_bytes:
            raise MetadataTooLargeError("metadata_too_large")
        payload = value
        if payload.startswith(_ZSTD_MAGIC):
            try:
                with zstandard.ZstdDecompressor().stream_reader(BytesIO(payload)) as stream:
                    payload = stream.read(max_bytes + 1)
            except zstandard.ZstdError as exc:
                raise ValueError("metadata_compression_invalid") from exc
        if len(payload) > max_bytes:
            raise MetadataTooLargeError("metadata_too_large")
        return payload.decode("utf-8")

    if not isinstance(value, str):
        raise ValueError("metadata_text_invalid")
    if len(value) > max_bytes:
        raise MetadataTooLargeError("metadata_too_large")
    if len(value.encode("utf-8")) > max_bytes:
        raise MetadataTooLargeError("metadata_too_large")
    return value


def strip_group_sender_prefix(content: str, sender_id: str) -> str:
    """Strip a group prefix only when it exactly matches the message sender."""
    if not sender_id:
        return content
    match = _GROUP_SENDER_PREFIX.match(content)
    if match is None or match.group("sender") != sender_id:
        return content
    return content[match.end() :]
