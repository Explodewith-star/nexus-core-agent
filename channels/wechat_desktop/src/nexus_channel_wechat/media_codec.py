"""Bounded local static decoding; no network, UI or implicit key discovery."""

from __future__ import annotations

import io
import struct
import subprocess
import sys
import threading
import warnings

import psutil
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image, ImageOps, UnidentifiedImageError

from nexus_channel_wechat.media_keys import MediaKeys

MAX_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 20_000_000
_CODES = frozenset(
    {
        "image_size_invalid",
        "image_container_invalid",
        "image_decode_failed",
        "image_decode_timeout",
        "image_decode_output_limit",
        "image_animation_unsupported",
        "image_pixel_limit",
        "image_format_unsupported",
        "image_decoder_unavailable",
    }
)


def _kill_tree(process: subprocess.Popen[bytes]) -> None:
    try:
        children = psutil.Process(process.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        children = []
    for child in children:
        try:
            child.kill()
        except psutil.NoSuchProcess:
            continue
    process.kill()


class ImageDecodeError(ValueError):
    """Fixed diagnostic codes, without media bytes or filesystem paths."""


def decrypt_image(data: bytes, keys: MediaKeys) -> bytes:
    if not data or len(data) > MAX_BYTES:
        raise ImageDecodeError("image_size_invalid")
    if not data.startswith(b"\x07\x08V2\x08\x07"):
        if data.startswith((b"\x07\x08",)):
            raise ImageDecodeError("image_encryption_unsupported")
        return data
    if len(data) < 31:
        raise ImageDecodeError("image_container_invalid")
    plain_size, xor_size = struct.unpack_from("<II", data, 6)
    encrypted_size = (plain_size // 16 + 1) * 16
    boundary = 15 + encrypted_size
    if not plain_size or boundary + xor_size > len(data):
        raise ImageDecodeError("image_container_invalid")
    mode = modes.ECB()  # noqa: S305 -- Existing WeChat V2 format.
    decoder = Cipher(algorithms.AES(keys.image), mode).decryptor()
    padded = decoder.update(data[15:boundary]) + decoder.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    try:
        head = unpadder.update(padded) + unpadder.finalize()
    except ValueError:
        raise ImageDecodeError("image_padding_invalid") from None
    if len(head) != plain_size:
        raise ImageDecodeError("image_plain_length_invalid")
    tail = len(data) - xor_size
    return head + data[boundary:tail] + bytes(value ^ keys.xor for value in data[tail:])


def decrypt_sticker(data: bytes, keys: MediaKeys) -> bytes:
    if not data or len(data) > MAX_BYTES or len(data) % 16:
        raise ImageDecodeError("sticker_container_invalid")
    decoder = Cipher(algorithms.AES(keys.sticker), modes.CBC(keys.sticker)).decryptor()
    padded = decoder.update(data) + decoder.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    try:
        return unpadder.update(padded) + unpadder.finalize()
    except ValueError:
        raise ImageDecodeError("sticker_padding_invalid") from None


def run_bounded(command: list[str], data: bytes, *, timeout: float = 10.0) -> bytes:
    """Bound stdout/stderr while feeding stdin; kill/reap children on every failure."""
    with subprocess.Popen(  # noqa: S603 -- Internal fixed executable and arguments.
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    ) as process:
        output = bytearray()
        errors = bytearray()
        exceeded = threading.Event()

        def drain(stream: io.BufferedReader | None, target: bytearray, limit: int) -> None:
            if stream is None:
                return
            while chunk := stream.read(65536):
                if len(target) + len(chunk) > limit:
                    exceeded.set()
                    _kill_tree(process)
                    return
                target.extend(chunk)

        def feed() -> None:
            if process.stdin is not None:
                try:
                    process.stdin.write(data)
                    process.stdin.close()
                except (BrokenPipeError, OSError):
                    # The child exit code/stderr below reports a failed decode.
                    return

        threads = [
            threading.Thread(target=drain, args=(process.stdout, output, MAX_BYTES)),
            threading.Thread(target=drain, args=(process.stderr, errors, 65536)),
            threading.Thread(target=feed),
        ]
        for thread in threads:
            thread.start()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(process)
            process.wait()
            raise ImageDecodeError("image_decode_timeout") from None
        finally:
            for thread in threads:
                thread.join()
        if exceeded.is_set():
            raise ImageDecodeError("image_decode_output_limit")
        code = errors.decode("ascii", errors="replace")
        if code in _CODES:
            raise ImageDecodeError(code)
        if process.returncode or errors:
            raise ImageDecodeError("image_decode_failed")
        return bytes(output)


def _one_png(data: bytes) -> bytes:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ImageDecodeError("image_decode_failed")
    position = 8
    while position + 12 <= len(data):
        size = struct.unpack_from(">I", data, position)[0]
        end = position + 12 + size
        if end > len(data):
            break
        if data[position + 4 : position + 8] == b"IEND":
            if end != len(data):
                raise ImageDecodeError("image_animation_unsupported")
            return data
        position = end
    raise ImageDecodeError("image_decode_failed")


def normalize_static(data: bytes) -> bytes:
    if not data or len(data) > MAX_BYTES:
        raise ImageDecodeError("image_size_invalid")
    if data.startswith(b"wxgf"):
        import imageio_ffmpeg

        # Container metadata can contain start codes; require the HEVC VPS NAL header.
        marker = data.find(b"\0\0\0\1\x40\x01", 4, 4096)
        if marker < 0:
            raise ImageDecodeError("image_container_invalid")
        result = run_bounded(
            [
                imageio_ffmpeg.get_ffmpeg_exe(),
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-xerror",
                "-threads",
                "1",
                "-max_alloc",
                "67108864",
                "-protocol_whitelist",
                "pipe",
                "-max_pixels",
                str(MAX_PIXELS),
                "-f",
                "hevc",
                "-i",
                "pipe:0",
                "-frames:v",
                "2",
                "-threads",
                "1",
                "-fps_mode",
                "passthrough",
                "-f",
                "image2pipe",
                "-c:v",
                "png",
                "pipe:1",
            ],
            data[marker:],
            timeout=8.0,
        )
        data = _one_png(result)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if image.format not in {"PNG", "JPEG", "GIF", "WEBP"}:
                    raise ImageDecodeError("image_format_unsupported")
                if image.width * image.height > MAX_PIXELS:
                    raise ImageDecodeError("image_pixel_limit")
                if getattr(image, "n_frames", 1) != 1:
                    raise ImageDecodeError("image_animation_unsupported")
                image.verify()
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                normalized = ImageOps.exif_transpose(image)
                normalized = normalized.convert(
                    "RGBA"
                    if "A" in normalized.getbands() or "transparency" in image.info
                    else "RGB"
                )
                normalized.info.clear()
                normalized.thumbnail((4096, 4096))
                output = io.BytesIO()
                normalized.save(output, format="PNG")
                if output.tell() > MAX_BYTES:
                    raise ImageDecodeError("image_decode_output_limit")
                return output.getvalue()
    except (
        UnidentifiedImageError,
        OSError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        SyntaxError,
    ):
        raise ImageDecodeError("image_decode_failed") from None


def decode_isolated(data: bytes) -> bytes:
    return run_bounded(
        [sys.executable, "-m", "nexus_channel_wechat.media_codec"], data, timeout=12.0
    )


def check_decoder() -> None:
    import imageio_ffmpeg

    version = run_bounded([imageio_ffmpeg.get_ffmpeg_exe(), "-version"], b"", timeout=3.0)
    if not version.startswith(b"ffmpeg version"):
        raise ImageDecodeError("image_decoder_unavailable")


def main() -> int:
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    try:
        output = normalize_static(data)
    except (ImageDecodeError, OSError, ImportError, RuntimeError) as error:
        code = str(error) if isinstance(error, ImageDecodeError) else "image_decoder_unavailable"
        sys.stderr.write(code)
        return 2
    sys.stdout.buffer.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
