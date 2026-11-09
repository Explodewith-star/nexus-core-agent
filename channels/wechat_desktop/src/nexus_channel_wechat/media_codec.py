"""Bounded local decoding; no network, UI or implicit key discovery.

Static media yields one PNG. Animated media (GIF/WEBP/wxgf) yields a small, bounded
sample of frames instead of a silent first-frame or a blanket rejection — the caller
must disclose that it is a sample.
"""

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
#: 送给模型的帧数上限。平台 `vision_max_images=3`，单张动图占满这 3 个位。
MAX_FRAMES = 3
#: **解码**帧数上限。必须远大于 ``MAX_FRAMES``：wxgf（HEVC）拿不到总帧数，
#: 只能先解一段再等距采样。此前直接按 ``max_frames + 1`` 解，等于"只在开头
#: 三帧里采样"——实测 33 帧的杰哥动图，末帧才是正脸回眸，而生产只看到第 0、2
#: 帧（两个一模一样的背影），于是模型把梗图当成"一张背影照片"。
MAX_SCAN_FRAMES = 120
#: 扫描期的字节预算。300x300 的动图单帧约 20~70KB，120 帧约 2~8MB。
MAX_SCAN_BYTES = 48 * 1024 * 1024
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


def run_bounded(
    command: list[str], data: bytes, *, timeout: float = 10.0, limit: int = MAX_BYTES
) -> bytes:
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
            threading.Thread(target=drain, args=(process.stdout, output, limit)),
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


def _split_pngs(data: bytes, *, limit: int) -> tuple[bytes, ...]:
    """Split a concatenated PNG stream (``image2pipe`` output) without trusting headers."""
    frames: list[bytes] = []
    position = 0
    while position < len(data):
        if not data.startswith(b"\x89PNG\r\n\x1a\n", position):
            raise ImageDecodeError("image_decode_failed")
        cursor = position + 8
        while True:
            if cursor + 12 > len(data):
                raise ImageDecodeError("image_decode_failed")
            size = struct.unpack_from(">I", data, cursor)[0]
            end = cursor + 12 + size
            if end > len(data):
                raise ImageDecodeError("image_decode_failed")
            if data[cursor + 4 : cursor + 8] == b"IEND":
                break
            cursor = end
        frames.append(data[position:end])
        if len(frames) > limit:
            raise ImageDecodeError("image_decode_output_limit")
        position = end
    if not frames:
        raise ImageDecodeError("image_decode_failed")
    return tuple(frames)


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


def _to_png(image: Image.Image) -> bytes:
    normalized = ImageOps.exif_transpose(image)
    normalized = normalized.convert(
        "RGBA" if "A" in normalized.getbands() or "transparency" in image.info else "RGB"
    )
    normalized.info.clear()
    normalized.thumbnail((4096, 4096))
    output = io.BytesIO()
    normalized.save(output, format="PNG")
    if output.tell() > MAX_BYTES:
        raise ImageDecodeError("image_decode_output_limit")
    return output.getvalue()


def _open_bounded(data: bytes) -> tuple[str, int, int]:
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in {"PNG", "JPEG", "GIF", "WEBP"}:
                raise ImageDecodeError("image_format_unsupported")
            if image.width * image.height > MAX_PIXELS:
                raise ImageDecodeError("image_pixel_limit")
            return str(image.format), int(image.width), int(image.height)


def _wxgf_frames(data: bytes, *, scan_frames: int) -> bytes:
    import imageio_ffmpeg

    # Container metadata can contain start codes; require the HEVC VPS NAL header.
    marker = data.find(b"\0\0\0\1\x40\x01", 4, 4096)
    if marker < 0:
        raise ImageDecodeError("image_container_invalid")
    return run_bounded(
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
            str(scan_frames),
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
        timeout=20.0,
        limit=MAX_SCAN_BYTES,
    )


def _sample_indices(total: int, limit: int) -> tuple[int, ...]:
    """Evenly spaced frame positions, always including the first and last frame."""
    if total <= limit:
        return tuple(range(total))
    if limit <= 1:
        return (0,)
    return tuple(sorted({round(index * (total - 1) / (limit - 1)) for index in range(limit)}))


def normalize_static(data: bytes) -> bytes:
    """Legacy single-frame contract: animated input is rejected, not sampled."""
    frames = normalize_frames(data, max_frames=MAX_FRAMES)
    if len(frames) != 1:
        raise ImageDecodeError("image_animation_unsupported")
    return frames[0]


def normalize_frames(data: bytes, *, max_frames: int = MAX_FRAMES) -> tuple[bytes, ...]:
    """Return 1..``max_frames`` normalized PNG frames.

    动图不再一律拒绝，也不偷偷只取首帧：按时间轴等距采样，并把"这是采样"的
    说明交给调用方写进消息。静态图仍只返回一帧，行为与以前一致。
    """
    if not 1 <= max_frames <= 4:
        raise ImageDecodeError("image_frame_limit_invalid")
    if not data or len(data) > MAX_BYTES:
        raise ImageDecodeError("image_size_invalid")
    try:
        if data.startswith(b"wxgf"):
            # **先解一段全片再采样**：HEVC 裸流读不到总帧数，而"只解
            # max_frames + 1 帧"等于只在开头采样。真实事故：33 帧的杰哥动图，
            # 末帧才是正脸回眸，生产只看到第 0、2 帧（两个一模一样的背影），
            # 于是模型把梗图当成"一张背影照片"。
            decoded = _split_pngs(
                _wxgf_frames(data, scan_frames=MAX_SCAN_FRAMES), limit=MAX_SCAN_FRAMES
            )
            chosen = [decoded[index] for index in _sample_indices(len(decoded), max_frames)]
            return tuple(_to_png(Image.open(io.BytesIO(png))) for png in chosen)
        _open_bounded(data)
        with Image.open(io.BytesIO(data)) as probe:
            total = int(getattr(probe, "n_frames", 1))
        if total <= 1:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data)) as image:
                    image.verify()
                with Image.open(io.BytesIO(data)) as image:
                    image.load()
                    return (_to_png(image),)
        frames: list[bytes] = []
        for index in _sample_indices(total, max_frames):
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data)) as image:
                    image.seek(index)
                    image.load()
                    frames.append(_to_png(image))
        return tuple(frames)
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


def decode_frames_isolated(data: bytes, *, max_frames: int = MAX_FRAMES) -> tuple[bytes, ...]:
    """Same isolation as :func:`decode_isolated`, but bounded multi-frame.

    输出上限按帧数放大：单帧可以合法接近 8 MiB，多帧再用单帧上限会被误判成
    ``image_decode_output_limit``。
    """
    output = run_bounded(
        [
            sys.executable,
            "-m",
            "nexus_channel_wechat.media_codec",
            "--frames",
            str(max_frames),
        ],
        data,
        timeout=12.0,
        limit=MAX_BYTES * max_frames,
    )
    return _split_pngs(output, limit=max_frames)


def check_decoder() -> None:
    import imageio_ffmpeg

    version = run_bounded([imageio_ffmpeg.get_ffmpeg_exe(), "-version"], b"", timeout=3.0)
    if not version.startswith(b"ffmpeg version"):
        raise ImageDecodeError("image_decoder_unavailable")


def main() -> int:
    """Default stays static-only; ``--frames N`` opts into bounded sampling."""
    max_frames = 0
    if "--frames" in sys.argv:
        position = sys.argv.index("--frames")
        try:
            max_frames = int(sys.argv[position + 1])
        except (IndexError, ValueError):
            sys.stderr.write("image_frame_limit_invalid")
            return 2
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    try:
        output = (
            b"".join(normalize_frames(data, max_frames=max_frames))
            if max_frames
            else normalize_static(data)
        )
    except (ImageDecodeError, OSError, ImportError, RuntimeError) as error:
        code = str(error) if isinstance(error, ImageDecodeError) else "image_decoder_unavailable"
        sys.stderr.write(code)
        return 2
    sys.stdout.buffer.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
