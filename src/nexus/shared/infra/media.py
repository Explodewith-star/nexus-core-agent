from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
import warnings
from dataclasses import asdict
from datetime import datetime

from PIL import Image, ImageOps, UnidentifiedImageError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from nexus.shared.application.llm import LlmImage
from nexus.shared.application.media import ImageScope, MediaError, StoredImage

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_IMAGE_SIDE = 4096
MAX_CACHE_WINDOW_BYTES = 32 * 1024 * 1024
_REF = re.compile(r"image:[0-9a-f]{64}\Z")
_SAVE_IMAGE = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 1 end
local used = tonumber(redis.call('GET', KEYS[2]) or '0')
local size = string.len(ARGV[1])
if used + size > tonumber(ARGV[3]) then return 0 end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
redis.call('INCRBY', KEYS[2], size)
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[2]) * 2)
return 1
"""


def normalize_image(data: bytes) -> tuple[bytes, str, int, int]:
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise MediaError("image_size_invalid")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as source:
                if source.format not in {"PNG", "JPEG", "GIF", "WEBP"}:
                    raise MediaError("image_format_unsupported")
                if source.width * source.height > MAX_IMAGE_PIXELS:
                    raise MediaError("image_pixels_exceeded")
                if getattr(source, "n_frames", 1) != 1:
                    raise MediaError("animated_image_not_supported")
                source.verify()
            with Image.open(io.BytesIO(data)) as source:
                preserve_png = source.format == "PNG"
                image = ImageOps.exif_transpose(source)
                alpha = image.mode in {"RGBA", "LA"} or "transparency" in image.info
                image = image.convert("RGBA" if alpha else "RGB")
                image.info.clear()
                image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
                out = io.BytesIO()
                use_png = alpha or preserve_png
                image.save(out, format="PNG" if use_png else "JPEG", quality=85)
                if len(out.getvalue()) > MAX_IMAGE_BYTES:
                    raise MediaError("image_size_invalid")
                return out.getvalue(), "image/png" if use_png else "image/jpeg", *image.size
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        raise MediaError("image_invalid") from exc


class RedisImageStore:
    """Ephemeral images; references are bound to their complete message scope."""

    def __init__(self, client: Redis, *, ttl_seconds: int = 3600) -> None:
        self._client = client
        self._ttl = ttl_seconds
        self._limiter = asyncio.Semaphore(2)

    async def save(self, scope: ImageScope, data: bytes, *, at: datetime) -> StoredImage:
        if any(not value for value in asdict(scope).values()):
            raise MediaError("image_scope_invalid")
        async with self._limiter:
            normalized, mime, width, height = await asyncio.to_thread(normalize_image, data)
        digest = hashlib.sha256(normalized).hexdigest()
        scope_json = json.dumps(asdict(scope), sort_keys=True, ensure_ascii=True)
        ref = "image:" + hashlib.sha256((scope_json + digest).encode()).hexdigest()
        record = {
            "scope": asdict(scope),
            "digest": digest,
            "mime_type": mime,
            "width": width,
            "height": height,
            "created_at": at.timestamp(),
            "data": base64.b64encode(normalized).decode("ascii"),
        }
        try:
            saved = await self._client.eval(
                _SAVE_IMAGE,
                2,
                "nexus:media:" + ref,
                f"nexus:media:budget:{int(at.timestamp()) // self._ttl}",
                json.dumps(record),
                self._ttl,
                MAX_CACHE_WINDOW_BYTES,
            )
        except RedisError as exc:
            raise MediaError("image_storage_unavailable") from exc
        if not saved:
            raise MediaError("image_cache_full")
        return StoredImage(media_ref=ref, mime_type=mime, width=width, height=height)

    async def read(self, ref: str, scope: ImageScope, *, at: datetime) -> LlmImage:
        if not _REF.fullmatch(ref):
            raise MediaError("image_reference_invalid")
        try:
            raw = await self._client.get("nexus:media:" + ref)
        except RedisError as exc:
            raise MediaError("image_storage_unavailable") from exc
        if raw is None:
            raise MediaError("image_missing_or_expired")
        try:
            record = json.loads(raw)
            if record["scope"] != asdict(scope):
                raise MediaError("image_scope_mismatch")
            if at.timestamp() >= float(record["created_at"]) + self._ttl:
                raise MediaError("image_missing_or_expired")
            data = base64.b64decode(record["data"], validate=True)
            if len(data) > MAX_IMAGE_BYTES or hashlib.sha256(data).hexdigest() != record["digest"]:
                raise MediaError("image_integrity_failed")
            scope_json = json.dumps(asdict(scope), sort_keys=True, ensure_ascii=True)
            expected = (
                "image:" + hashlib.sha256((scope_json + record["digest"]).encode()).hexdigest()
            )
            if expected != ref or record["mime_type"] not in {"image/png", "image/jpeg"}:
                raise MediaError("image_integrity_failed")
            return LlmImage(
                source_message_id=scope.message_id,
                media_ref=ref,
                mime_type=record["mime_type"],
                data=data,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise MediaError("image_record_invalid") from exc
