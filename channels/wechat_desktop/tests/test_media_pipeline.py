from __future__ import annotations

import argparse
import io
import struct
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, Mock

import imageio_ffmpeg
import pytest
import zstandard
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image, ImageStat

from nexus_channel_wechat import media_setup
from nexus_channel_wechat.local_images import LocalImageReader
from nexus_channel_wechat.local_stickers import LocalStickerReader
from nexus_channel_wechat.local_videos import LocalVideoThumbnailReader
from nexus_channel_wechat.media_codec import (
    MAX_BYTES,
    MAX_FRAMES,
    ImageDecodeError,
    decode_frames_isolated,
    decode_isolated,
    decrypt_image,
    normalize_static,
    run_bounded,
)
from nexus_channel_wechat.media_keys import (
    CurrentUserProtection,
    KeyScope,
    MediaKeyError,
    MediaKeys,
    MediaKeyStore,
)
from nexus_channel_wechat.messages import RawMessage
from nexus_channel_wechat.source import WechatDbSource
from test_local_media_ingest import CONFIG, PART, RAW

SCOPE = KeyScope("wxid_self", "wx-1", "4.1.15.56", "synthetic-session")
KEYS = MediaKeys.derive(123456, SCOPE.account)


class Protection:
    def protect(self, data: bytes, binding: bytes) -> bytes:
        return binding + b"\0" + data

    def unprotect(self, data: bytes, binding: bytes) -> bytes:
        prefix = binding + b"\0"
        if not data.startswith(prefix):
            raise MediaKeyError("media_key_unprotect_failed")
        return data[len(prefix) :]

    def restrict(self, path: Path) -> None:
        assert path.is_file()


def png(*, frames: int = 1) -> bytes:
    output = io.BytesIO()
    image = Image.new("RGB", (64, 32), color="red")
    if frames > 1:
        image.save(
            output,
            format="GIF",
            save_all=True,
            append_images=[Image.new("RGB", image.size, color="blue")],
        )
    else:
        image.save(output, format="PNG")
    return output.getvalue()


def encrypted(data: bytes, *, plain_size: int = 17, xor_size: int = 7) -> bytes:
    padder = padding.PKCS7(128).padder()
    head = padder.update(data[:plain_size]) + padder.finalize()
    encryptor = Cipher(algorithms.AES(KEYS.image), modes.ECB()).encryptor()  # noqa: S305
    header = b"\x07\x08V2\x08\x07" + struct.pack("<II", plain_size, xor_size) + b"\0"
    return (
        header
        + encryptor.update(head)
        + encryptor.finalize()
        + data[plain_size : len(data) - xor_size]
        + bytes(value ^ KEYS.xor for value in data[-xor_size:])
    )


def encrypted_sticker(data: bytes, key: bytes = KEYS.sticker) -> bytes:
    padder = padding.PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(key)).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def store_at(tmp_path: Path) -> MediaKeyStore:
    store = MediaKeyStore(tmp_path / "keys.bin", protection=Protection())
    store.save(SCOPE, KEYS)
    return store


def test_key_roundtrip_and_repr_redaction(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    assert store.load(SCOPE) == KEYS
    assert "123456" not in repr(KEYS)
    assert KEYS.image.hex() not in repr(KEYS)
    assert list(tmp_path.iterdir()) == [store.path]


@pytest.mark.parametrize(
    "scope",
    [
        replace(SCOPE, account="other"),
        replace(SCOPE, instance="other"),
        replace(SCOPE, version="other"),
        replace(SCOPE, session="other"),
    ],
)
def test_key_scope_mismatch_rejected(tmp_path: Path, scope: KeyScope) -> None:
    with pytest.raises(MediaKeyError, match="unprotect_failed"):
        store_at(tmp_path).load(scope)


@pytest.mark.parametrize("content", [b"", b"x" * 65537, b"damaged"])
def test_corrupt_store_rejected(tmp_path: Path, content: bytes) -> None:
    store = store_at(tmp_path)
    store.path.write_bytes(content)
    with pytest.raises(MediaKeyError):
        store.load(SCOPE)


def test_acl_failure_does_not_replace_old_store(tmp_path: Path) -> None:
    store = store_at(tmp_path)
    before = store.path.read_bytes()
    protection = Mock(wraps=Protection())
    protection.restrict.side_effect = MediaKeyError("media_key_acl_failed")
    with pytest.raises(MediaKeyError, match="acl_failed"):
        MediaKeyStore(store.path, protection=protection).save(SCOPE, KEYS)
    assert store.path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [store.path]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_real_current_user_dpapi_roundtrip_only_synthetic_keys(tmp_path: Path) -> None:
    import importlib

    store = MediaKeyStore(tmp_path / "keys.bin", protection=CurrentUserProtection())
    store.save(SCOPE, KEYS)
    assert store.load(SCOPE) == KEYS
    assert KEYS.image.hex().encode() not in store.path.read_bytes()
    security = importlib.import_module("win32security")
    descriptor = security.GetNamedSecurityInfo(
        str(store.path), security.SE_FILE_OBJECT, security.DACL_SECURITY_INFORMATION
    )
    acl = descriptor.GetSecurityDescriptorDacl()
    assert acl.GetAceCount() == 1
    assert acl.GetAce(0)[0][0] == security.ACCESS_ALLOWED_ACE_TYPE
    assert descriptor.GetSecurityDescriptorControl()[0] & security.SE_DACL_PROTECTED
    with pytest.raises(MediaKeyError):
        store.load(replace(SCOPE, account="other"))


@pytest.mark.parametrize("plain_size", [16, 17, 32])
def test_v2_production_decryption_matches_original(plain_size: int) -> None:
    data = png()
    assert decrypt_image(encrypted(data, plain_size=plain_size), KEYS) == data


def test_invalid_key_or_truncation_not_accepted() -> None:
    with pytest.raises(ImageDecodeError):
        decrypt_image(encrypted(png()), MediaKeys.derive(999, SCOPE.account))
    with pytest.raises(ImageDecodeError):
        decrypt_image(encrypted(png())[:24], KEYS)


def test_normalization_and_isolation_preserve_pixels() -> None:
    source = png()
    normalized = decode_isolated(source)
    with Image.open(io.BytesIO(normalized)) as image:
        assert image.size == (64, 32)
        assert image.getpixel((0, 0)) == (255, 0, 0)
        assert not image.info


def test_animated_image_never_becomes_first_frame() -> None:
    with pytest.raises(ImageDecodeError, match="animation_unsupported"):
        normalize_static(png(frames=2))
    with pytest.raises(ImageDecodeError, match="animation_unsupported"):
        decode_isolated(png(frames=2))


@pytest.mark.parametrize("data", [b"invalid", b"wxgfbroken", b"x" * (MAX_BYTES + 1)])
def test_invalid_media_rejected(data: bytes) -> None:
    with pytest.raises(ImageDecodeError):
        normalize_static(data)


@pytest.mark.parametrize("frames", [1, 2])
@pytest.mark.parametrize("header_noise", [False, True])
def test_synthetic_hevc_checks_whole_static_stream(frames: int, header_noise: bool) -> None:
    # Original generated colors only; no real user image or network access.
    command = [
        imageio_ffmpeg.get_ffmpeg_exe(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=64x32:r=1",
        "-frames:v",
        str(frames),
        "-c:v",
        "libx265",
        "-threads",
        "1",
        "-x265-params",
        "log-level=error:pools=none:frame-threads=1",
        "-f",
        "hevc",
        "pipe:1",
    ]
    result = subprocess.run(command, capture_output=True, timeout=15, check=True)  # noqa: S603
    metadata = b"\0\0\0\1\0\1" + b"x" * 78 if header_noise else b""
    wrapped = b"wxgf" + b"\0" * 16 + metadata + result.stdout
    if frames > 1:
        with pytest.raises(ImageDecodeError, match="animation_unsupported"):
            decode_isolated(wrapped)
    else:
        decoded = decode_isolated(wrapped)
        with Image.open(io.BytesIO(decoded)) as image:
            assert image.size == (64, 32)
            pixel = image.getpixel((0, 0))
            assert isinstance(pixel, tuple) and pixel[0] > 240


def test_wxgf_animation_is_sampled_into_multiple_frames() -> None:
    """wxgf(HEVC) 动图必须能被抽成多帧；这是微信动图表情的真实容器。"""
    command = [
        imageio_ffmpeg.get_ffmpeg_exe(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=64x32:r=1",
        "-frames:v",
        "3",
        "-c:v",
        "libx265",
        "-threads",
        "1",
        "-x265-params",
        "log-level=error:pools=none:frame-threads=1",
        "-f",
        "hevc",
        "pipe:1",
    ]
    result = subprocess.run(command, capture_output=True, timeout=15, check=True)  # noqa: S603
    wrapped = b"wxgf" + b"\0" * 16 + result.stdout

    frames = decode_frames_isolated(wrapped)

    assert len(frames) == MAX_FRAMES
    for frame in frames:
        with Image.open(io.BytesIO(frame)) as image:
            assert image.size == (64, 32)


def test_wxgf_animation_samples_the_whole_clip_not_just_the_opening() -> None:
    """回归：33 帧的动图，末帧才有关键画面，采样必须看得到它。

    真实事故：杰哥动图 33 帧，前 30 帧是两个几乎一样的背影，末帧才是正脸回眸。
    旧实现按 ``max_frames + 1`` 解码，等价于"只在开头三帧里采样"，于是模型把
    梗图当成一张背影照片。这条用例构造"只有末帧是亮的"，旧实现必然拿不到亮帧。
    """
    command = [
        imageio_ffmpeg.get_ffmpeg_exe(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=64x32:r=1",
        "-frames:v",
        "33",
        "-vf",
        "geq=lum='if(eq(N,32),235,16)':cb=128:cr=128",
        "-c:v",
        "libx265",
        "-threads",
        "1",
        "-x265-params",
        "log-level=error:pools=none:frame-threads=1",
        "-pix_fmt",
        "yuv420p",
        "-f",
        "hevc",
        "pipe:1",
    ]
    result = subprocess.run(command, capture_output=True, timeout=30, check=True)  # noqa: S603
    wrapped = b"wxgf" + b"\0" * 16 + result.stdout

    frames = decode_frames_isolated(wrapped, max_frames=3)

    assert len(frames) == 3
    brightness = []
    for frame in frames:
        with Image.open(io.BytesIO(frame)) as image:
            brightness.append(ImageStat.Stat(image.convert("L")).mean[0])
    assert max(brightness) > 180, f"末帧的亮画面必须被采到，实际 {brightness}"
    assert min(brightness) < 60, f"开头的暗帧也要保留，实际 {brightness}"


def test_decoder_timeout_and_output_budget() -> None:
    with pytest.raises(ImageDecodeError, match="timeout"):
        run_bounded([sys.executable, "-c", "import time; time.sleep(20)"], b"", timeout=0.1)
    with pytest.raises(ImageDecodeError, match="output_limit"):
        run_bounded(
            [sys.executable, "-c", f"import sys; sys.stdout.buffer.write(b'x'*{MAX_BYTES + 1})"],
            b"",
        )


def local_db(tmp_path: Path) -> tuple[Mock, Path]:
    import hashlib
    from datetime import datetime
    from zoneinfo import ZoneInfo

    month = datetime.fromtimestamp(RAW.create_time, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
    path = (
        tmp_path
        / "account"
        / "msg"
        / "attach"
        / hashlib.md5(RAW.chat_id.encode(), usedforsecurity=False).hexdigest()
        / month
        / "Img"
        / ("a" * 32 + ".dat")
    )
    path.parent.mkdir(parents=True)
    path.write_bytes(encrypted(png()))
    db = Mock(
        wxid=SCOPE.account,
        account_dir=str(tmp_path / "account"),
        get_message_rows_for_media=Mock(
            return_value=[
                {
                    "local_id": RAW.local_id,
                    "local_type": 3,
                    "create_time": RAW.create_time,
                    "packed_info": b"a" * 32,
                    "shard": "snapshot-current.db",
                }
            ]
        ),
    )
    return db, path


def video_db(tmp_path: Path, *, thumb: bool = True) -> tuple[Mock, Path]:
    """视频消息布局：`msg/video/<YYYY-MM>/<id>_thumb.jpg`（明文 jpg，无需密钥）。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    identifier = "d" * 32
    month = datetime.fromtimestamp(RAW.create_time, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
    path = tmp_path / "account" / "msg" / "video" / month / f"{identifier}_thumb.jpg"
    path.parent.mkdir(parents=True)
    if thumb:
        output = io.BytesIO()
        Image.new("RGB", (64, 32), color="green").save(output, format="JPEG")
        path.write_bytes(output.getvalue())
    db = Mock(
        wxid=SCOPE.account,
        account_dir=str(tmp_path / "account"),
        get_message_rows_for_media=Mock(
            return_value=[
                {
                    "local_id": RAW.local_id,
                    "local_type": 43,
                    "create_time": RAW.create_time,
                    # 真实形态：protobuf 明文里夹着 32 位 ASCII 十六进制。
                    "packed_info": b"\x08\x06\x10\x01\x22\x22\x42\x20" + identifier.encode(),
                    "shard": "snapshot-current.db",
                }
            ]
        ),
    )
    return db, path


def test_video_cover_is_read_without_media_keys(tmp_path: Path) -> None:
    """视频封面是明文 jpg：实测 7/7 条视频消息都能命中，且不需要 DPAPI 密钥。"""
    db, path = video_db(tmp_path)
    reader = LocalVideoThumbnailReader(decode=decode_frames_isolated)

    frames = reader(db, replace(RAW, msg_type="video"))

    assert len(frames) == 1
    with Image.open(io.BytesIO(frames[0])) as image:
        assert image.size == (64, 32)
    assert path.is_file()


def test_video_without_cover_reports_missing_instead_of_guessing(tmp_path: Path) -> None:
    db, _ = video_db(tmp_path, thumb=False)
    reader = LocalVideoThumbnailReader(decode=decode_frames_isolated)

    with pytest.raises(ImageDecodeError, match="not_available_locally"):
        reader(db, replace(RAW, msg_type="video"))


def _png() -> bytes:
    import io as _io

    from PIL import Image as _Image

    buffer = _io.BytesIO()
    _Image.new("RGB", (4, 4), (10, 20, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def test_whitelist_is_read_live_so_a_newly_allowed_chat_works_immediately() -> None:
    """判准入时要**现取**名单，不能用启动时那一份。

    2026-11-24 实测：13:25 把「平职.Net深入学习交流群」加进白名单，13:26–14:55
    这个群的图片仍然全被判「未获准」——采集走的是平台下发的实时 ACL，
    图片识别却按启动时的 env 名单判，两个白名单在同一个进程里。
    """
    from nexus_channel_wechat.media import ImageEventMapper

    allowed: set[str] = set()
    mapper = ImageEventMapper(
        config=CONFIG,
        read=lambda _: (_png(),),
        upload=Mock(return_value=PART),
        whitelist=lambda: frozenset(allowed),
    )

    denied = mapper(RAW)
    assert denied["content_parts"][0]["event"] == "media.image_unavailable"

    allowed.add(RAW.chat_id)
    accepted = mapper(RAW)
    assert accepted["content_parts"][0].get("event") != "media.image_unavailable"
    assert "media_ref" in accepted["content_parts"][0]


def test_video_row_is_mapped_to_a_captioned_image_part(tmp_path: Path) -> None:
    from nexus_channel_wechat.media import ImageEventMapper

    db, _ = video_db(tmp_path)
    reader = LocalVideoThumbnailReader(decode=decode_frames_isolated)
    source = WechatDbSource(db, video_reader=reader)
    upload = Mock(return_value=PART)

    event = ImageEventMapper(config=CONFIG, read=lambda _: (), upload=upload)(
        replace(RAW, msg_type="video")
    )

    assert event["content_parts"][0]["event"] == "media.image_unavailable"
    event = ImageEventMapper(
        config=CONFIG, read=None, upload=upload, read_video=source.read_local_video
    )(replace(RAW, msg_type="video"))
    assert event["content_parts"][0]["caption"].startswith("这是一段视频的封面")
    assert "media_ref" in event["content_parts"][0]


def local_sticker_db(tmp_path: Path, payload: bytes) -> tuple[Mock, RawMessage, Path]:
    import hashlib
    from datetime import datetime
    from zoneinfo import ZoneInfo

    identifier = "c" * 32
    month = datetime.fromtimestamp(RAW.create_time, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
    account = tmp_path / "account"
    path = (
        account
        / "msg"
        / "attach"
        / hashlib.md5(RAW.chat_id.encode(), usedforsecurity=False).hexdigest()
        / month
        / "Emoticon"
        / f"{identifier}.dat"
    )
    path.parent.mkdir(parents=True)
    path.write_bytes(payload)
    row = {
        "local_id": RAW.local_id,
        "local_type": 47,
        "create_time": RAW.create_time,
        "content": f'<msg><emoji md5="{identifier}" aeskey="not-used"/></msg>'.encode(),
        "source": b"",
        "shard": "snapshot-current.db",
    }
    db = Mock(
        wxid=SCOPE.account,
        account_dir=str(account),
        get_message_rows_for_media=Mock(return_value=[row]),
    )
    return db, replace(RAW, msg_type="动画表情"), path


def favorited_sticker_db(
    tmp_path: Path, payload: bytes, *, thumb_payload: bytes | None = None
) -> tuple[Mock, RawMessage, Path, Path | None]:
    """收藏表情布局：`business/emoticon/Persist/<md5[:2]>/<md5>`（缩略图同名 `.thumb`）。

    实测 `emoticon.db` 的 `kNonStoreEmoticonTable` 与之 8/8 对应，所以这是"用户自己
    收藏的表情"唯一可靠的本地定位方式——扫 `business/emoticon` 根目录只会看到桶名。
    """
    identifier = "c" * 32
    account = tmp_path / "account"
    path = account / "business" / "emoticon" / "Persist" / identifier[:2] / identifier
    path.parent.mkdir(parents=True)
    path.write_bytes(payload)
    thumb: Path | None = None
    if thumb_payload is not None:
        thumb = account / "business" / "emoticon" / "Thumb" / identifier[:2] / f"{identifier}.thumb"
        thumb.parent.mkdir(parents=True)
        thumb.write_bytes(thumb_payload)
    row = {
        "local_id": RAW.local_id,
        "local_type": 47,
        "create_time": RAW.create_time,
        "content": f'<msg><emoji md5="{identifier}" aeskey="not-used"/></msg>'.encode(),
        "source": b"",
        "shard": "snapshot-current.db",
    }
    db = Mock(
        wxid=SCOPE.account,
        account_dir=str(account),
        get_message_rows_for_media=Mock(return_value=[row]),
    )
    return db, replace(RAW, msg_type="动画表情"), path, thumb


def test_local_sticker_reader_finds_favorited_sticker_in_hashed_bucket(
    tmp_path: Path,
) -> None:
    """回归：收藏表情在两级哈希桶里，扫根目录永远读不到。"""
    db, raw, path, _ = favorited_sticker_db(tmp_path, encrypted_sticker(png()))
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    result = reader(db, raw)

    with Image.open(io.BytesIO(result[0])) as image:
        assert image.size == (64, 32)
    assert path.is_file()


def test_local_sticker_reader_prefers_full_persist_over_thumb(tmp_path: Path) -> None:
    """Persist 与 Thumb 都能解码但内容不同时，必须只取原图。

    回归实测 bug：实测收藏项原图 850×850、缩略图 160×160，两者是**不同内容**。
    早期实现把两个文件一起当候选解码，得到两个不同摘要后判成
    ``image_identifier_ambiguous``——8 个收藏表情里有 5 个被误拒。
    """
    output = io.BytesIO()
    Image.new("RGB", (16, 16), color="blue").save(output, format="PNG")
    thumb_png = output.getvalue()
    assert thumb_png != png()
    db, raw, _, thumb = favorited_sticker_db(
        tmp_path, encrypted_sticker(png()), thumb_payload=encrypted_sticker(thumb_png)
    )
    assert thumb is not None
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    result = reader(db, raw)

    with Image.open(io.BytesIO(result[0])) as image:
        assert image.size == (64, 32)


def test_local_sticker_reader_falls_back_to_thumb_when_persist_missing(
    tmp_path: Path,
) -> None:
    db, raw, path, _ = favorited_sticker_db(tmp_path, encrypted_sticker(png()))
    path.unlink()
    thumb = tmp_path / "account" / "business" / "emoticon" / "Thumb" / "cc" / ("c" * 32 + ".thumb")
    thumb.parent.mkdir(parents=True)
    thumb.write_bytes(encrypted_sticker(png()))
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    result = reader(db, raw)

    with Image.open(io.BytesIO(result[0])) as image:
        assert image.size == (64, 32)


def test_local_sticker_reader_finds_recently_cached_sticker(tmp_path: Path) -> None:
    """实测回归：用户刚发的表情在 `cache/<月>/Emoticon/<桶>/<md5>`，不在收藏桶里。

    真实事故：私聊 `:570` 发的表情就只存在于该路径，旧实现只搜 `Persist`／会话
    `msg/attach`，于是 15 秒后报 `image_not_available_locally`，用户看到
    「密钥已失效」这句错话。
    """
    db, raw, path, _ = favorited_sticker_db(tmp_path, encrypted_sticker(png()))
    path.unlink()
    cached = tmp_path / "account" / "cache" / "2026-11" / "Emoticon" / "cc" / ("c" * 32)
    cached.parent.mkdir(parents=True)
    cached.write_bytes(encrypted_sticker(png()))
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    result = reader(db, raw)

    with Image.open(io.BytesIO(result[0])) as image:
        assert image.size == (64, 32)


def test_local_sticker_reader_reports_unavailable_when_not_favorited(
    tmp_path: Path,
) -> None:
    """未收藏且微信未下载的表情没有本地文件：必须明确报缺，不猜、不联网。"""
    db, raw, path, _ = favorited_sticker_db(tmp_path, encrypted_sticker(png()))
    path.unlink()
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    with pytest.raises(ImageDecodeError, match="image_not_available_locally"):
        reader(db, raw)


def test_local_sticker_reader_uses_account_cache_key_and_exact_message(
    tmp_path: Path,
) -> None:
    db, raw, path = local_sticker_db(tmp_path, encrypted_sticker(png()))
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    result = reader(db, raw)

    with Image.open(io.BytesIO(result[0])) as image:
        assert image.size == (64, 32)
    db.get_message_rows_for_media.assert_called_once_with(raw.chat_id, raw.local_id)
    assert list(path.parent.iterdir()) == [path]


def test_local_sticker_reader_decompresses_group_metadata(tmp_path: Path) -> None:
    db, raw, _ = local_sticker_db(tmp_path, encrypted_sticker(png()))
    row = db.get_message_rows_for_media.return_value[0]
    raw = replace(raw, is_group=True, sender_id="wxid_test_sender")
    row["content"] = zstandard.ZstdCompressor().compress(b"wxid_test_sender:\n" + row["content"])
    row["source"] = zstandard.ZstdCompressor().compress(b"<msgsource/>")
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    result = reader(db, raw)

    with Image.open(io.BytesIO(result[0])) as image:
        assert image.size == (64, 32)


def test_local_sticker_reader_bounds_decompressed_group_metadata(tmp_path: Path) -> None:
    db, raw, _ = local_sticker_db(tmp_path, encrypted_sticker(png()))
    row = db.get_message_rows_for_media.return_value[0]
    row["content"] = zstandard.ZstdCompressor().compress(b"<msg>" + b" " * (64 * 1024) + b"</msg>")
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    with pytest.raises(ImageDecodeError, match="sticker_metadata_too_large"):
        reader(db, raw)


def test_local_sticker_reader_returns_every_sampled_animation_frame(
    tmp_path: Path,
) -> None:
    """动图表情返回多帧，而不是拒绝或只留首帧（旧策略已作废）。"""
    db, raw, _ = local_sticker_db(tmp_path, encrypted_sticker(png(frames=2)))
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    frames = reader(db, raw)

    assert len(frames) > 1
    for frame in frames:
        with Image.open(io.BytesIO(frame)) as image:
            assert image.size == (64, 32)


def test_local_sticker_reader_rejects_ambiguous_current_rows_keeps_frames(
    tmp_path: Path,
) -> None:
    """同层级多份副本若帧内容不一致，仍要判歧义而不是随便挑一份。"""
    db, raw, path = local_sticker_db(tmp_path, encrypted_sticker(png()))
    path.with_name(path.stem + "_copy" + path.suffix).write_bytes(encrypted_sticker(png(frames=2)))
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    with pytest.raises(ImageDecodeError, match="image_identifier_ambiguous"):
        reader(db, raw)


def test_local_sticker_reader_rejects_ambiguous_current_rows(tmp_path: Path) -> None:
    db, raw, _ = local_sticker_db(tmp_path, encrypted_sticker(png()))
    db.get_message_rows_for_media.return_value.append(
        {**db.get_message_rows_for_media.return_value[0], "shard": "snapshot-other.db"}
    )
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    with pytest.raises(ImageDecodeError, match="image_source_ambiguous"):
        reader(db, raw)


def test_exact_source_to_mapper_upload_without_vendor_or_plaintext_files(tmp_path: Path) -> None:
    from nexus_channel_wechat.media import ImageEventMapper

    db, path = local_db(tmp_path)
    db.get_message_rows_for_media.return_value.insert(
        0,
        {
            "local_id": RAW.local_id,
            "local_type": 3,
            "create_time": RAW.create_time - 1,
            "packed_info": b"b" * 32,
            "shard": "snapshot-other.db",
        },
    )
    store = store_at(tmp_path)
    reader = LocalImageReader(store, SCOPE, identity=lambda: (SCOPE.version, SCOPE.session))
    source = WechatDbSource(db, image_reader=reader)
    upload = Mock(return_value=PART)
    event = ImageEventMapper(config=CONFIG, read=source.read_local_image, upload=upload)(RAW)
    assert event["content_parts"] == [PART]
    with Image.open(io.BytesIO(upload.call_args.args[1])) as image:
        assert image.size == (64, 32)
    assert db.get_message_rows_for_media.return_value[0]["shard"] != RAW.source_shard
    db.get_message_rows_for_media.assert_called_once_with(RAW.chat_id, RAW.local_id)
    db.get_message_row.assert_not_called()
    assert list(path.parent.iterdir()) == [path]
    db.cfg_dword.assert_not_called()


def test_animated_image_file_yields_every_sampled_frame(tmp_path: Path) -> None:
    """动图不再被拒：读取器返回多帧，供 mapper 各传一张。"""
    db, path = local_db(tmp_path)
    path.write_bytes(encrypted(png(frames=2)))
    reader = LocalImageReader(
        store_at(tmp_path), SCOPE, identity=lambda: (SCOPE.version, SCOPE.session)
    )

    frames = reader(db, RAW)

    assert len(frames) > 1
    for frame in frames:
        with Image.open(io.BytesIO(frame)) as image:
            assert image.size == (64, 32)


def test_animation_stored_in_dat_wins_over_static_hd_copy(tmp_path: Path) -> None:
    """实测 23 对同源文件：动图的动作只在 `.dat`，`_h.dat` 是静态副本。

    旧实现优先读 `_h.dat`，于是动图一律被当成静态图——这条回归锁住"以动画优先"。
    """
    db, path = local_db(tmp_path)
    path.write_bytes(encrypted(png(frames=2)))
    path.with_name(path.stem + "_h.dat").write_bytes(encrypted(png()))
    reader = LocalImageReader(
        store_at(tmp_path), SCOPE, identity=lambda: (SCOPE.version, SCOPE.session)
    )

    frames = reader(db, RAW)

    assert len(frames) > 1


def test_unreadable_variant_falls_back_to_the_other_file(tmp_path: Path) -> None:
    """`_h.dat` 有过 9.7 MB 超上限、MPO 变体被格式门禁拒的实测样本，不能因此整条失败。"""
    db, path = local_db(tmp_path)
    path.write_bytes(encrypted(b"not-an-image"))
    path.with_name(path.stem + "_h.dat").write_bytes(encrypted(png()))
    reader = LocalImageReader(
        store_at(tmp_path), SCOPE, identity=lambda: (SCOPE.version, SCOPE.session)
    )

    frames = reader(db, RAW)

    assert len(frames) == 1
    with Image.open(io.BytesIO(frames[0])) as image:
        assert image.size == (64, 32)


def test_ambiguous_current_snapshot_rows_never_guess(tmp_path: Path) -> None:
    db, _ = local_db(tmp_path)
    db.get_message_rows_for_media.return_value.append(
        {
            **db.get_message_rows_for_media.return_value[0],
            "shard": "snapshot-another.db",
        }
    )
    decode = Mock()
    reader = LocalImageReader(
        store_at(tmp_path), SCOPE, identity=lambda: (SCOPE.version, SCOPE.session), decode=decode
    )

    with pytest.raises(ImageDecodeError, match="image_source_ambiguous"):
        reader(db, RAW)

    decode.assert_not_called()


def test_missing_file_retries_only_twice(tmp_path: Path) -> None:
    db, path = local_db(tmp_path)
    path.unlink()
    sleep = Mock()
    reader = LocalImageReader(
        store_at(tmp_path), SCOPE, identity=lambda: (SCOPE.version, SCOPE.session), sleep=sleep
    )
    with pytest.raises(ImageDecodeError, match="not_available_locally"):
        reader(db, RAW)
    assert sleep.call_count == 2


@pytest.mark.parametrize("failure", ["wrong_account", "wrong_version", "missing_key"])
def test_key_failures_do_not_query_media_or_retry(tmp_path: Path, failure: str) -> None:
    db, _ = local_db(tmp_path)
    store = store_at(tmp_path)
    if failure == "wrong_account":
        db.wxid = "other"
    elif failure == "missing_key":
        store.path.unlink()
    sleep = Mock()
    reader = LocalImageReader(
        store,
        SCOPE,
        sleep=sleep,
        identity=lambda: ("other" if failure == "wrong_version" else SCOPE.version, SCOPE.session),
    )
    with pytest.raises(MediaKeyError):
        reader(db, RAW)
    db.get_message_rows_for_media.assert_not_called()
    sleep.assert_not_called()


def test_initializer_checks_client_version_before_memory_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(media_setup, "client_version", lambda pid: "unknown")
    reader = Mock()
    monkeypatch.setattr(media_setup, "Win32MemoryReader", reader)
    with pytest.raises(MediaKeyError, match="version_unsupported"):
        media_setup.initialize(argparse.Namespace(pid=123))
    reader.assert_not_called()


def test_current_client_refresh_uses_fixed_sample_and_supervised_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = tmp_path / "approved.dat"
    sample.write_bytes(b"\x07\x08V2\x08\x07" + bytes(64))
    run = Mock(
        return_value=subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=b"media_keys_saved verified_samples=1\n",
            stderr=b"",
        )
    )
    monkeypatch.setattr(media_setup, "running_client_identity", lambda: (SCOPE.version, "123:456"))
    monkeypatch.setattr("subprocess.run", run)

    scope, verified = media_setup.initialize_current_client(
        account=SCOPE.account,
        instance=SCOPE.instance,
        sample=str(sample),
        output=str(tmp_path / "protected.bin"),
    )

    assert scope == KeyScope(SCOPE.account, SCOPE.instance, SCOPE.version, "123:456")
    assert verified == 1
    arguments = run.call_args.args[0]
    assert arguments[arguments.index("--pid") + 1] == "123"
    assert arguments[arguments.index("--sample") + 1] == str(sample)
    assert "--authorize-runtime-read-and-save" in arguments
    assert "--worker" in arguments
    assert run.call_args.kwargs["timeout"] == 30


def test_current_client_refresh_preserves_machine_error_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = tmp_path / "approved.dat"
    sample.write_bytes(b"\x07\x08V2\x08\x07" + bytes(64))
    monkeypatch.setattr(media_setup, "running_client_identity", lambda: (SCOPE.version, "123:456"))
    monkeypatch.setattr(
        "subprocess.run",
        Mock(
            return_value=subprocess.CompletedProcess(
                args=[], returncode=2, stdout=b"", stderr=b"media_sample_v2_required\n"
            )
        ),
    )

    with pytest.raises(MediaKeyError, match="media_sample_v2_required"):
        media_setup.initialize_current_client(
            account=SCOPE.account,
            instance=SCOPE.instance,
            sample=str(sample),
            output=str(tmp_path / "protected.bin"),
        )


@pytest.mark.parametrize("version", [SCOPE.version, "4.2.0.13"])
@pytest.mark.parametrize("valid", [True, False])
def test_initializer_only_saves_after_sample_validation_and_handle_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, valid: bool
) -> None:
    from nexus_channel_wechat.media_probe import MediaSeed

    sample = tmp_path / "authorized.dat"
    sample.write_bytes(encrypted(png()))
    args = argparse.Namespace(
        pid=123,
        account=SCOPE.account,
        instance=SCOPE.instance,
        sample=str(sample),
        output=str(tmp_path / "protected.bin"),
    )
    monkeypatch.setattr(media_setup, "client_version", lambda pid: version)
    monkeypatch.setattr(media_setup, "client_session", lambda pid: SCOPE.session)
    monkeypatch.setattr(media_setup, "running_client_identity", lambda: (version, SCOPE.session))
    reader = MagicMock()
    reader.__enter__.return_value.weixin_module.return_value = (0x10000, 4096)
    monkeypatch.setattr(media_setup, "Win32MemoryReader", lambda pid: reader)
    monkeypatch.setattr(
        media_setup, "probe_media_seed", lambda *args, **kwargs: MediaSeed(123456, 0)
    )

    def decode(data: bytes) -> bytes:
        reader.__exit__.assert_called_once()
        if not valid:
            raise ImageDecodeError("image_decode_failed")
        return normalize_static(data)

    monkeypatch.setattr(media_setup, "decode_isolated", decode)
    store = Mock()
    monkeypatch.setattr(media_setup, "MediaKeyStore", lambda path: store)
    scope = KeyScope(SCOPE.account, SCOPE.instance, version, SCOPE.session)
    if valid:
        media_setup.initialize(args)
        store.save.assert_called_once_with(scope, KEYS)
    else:
        with pytest.raises(ImageDecodeError):
            media_setup.initialize(args)
        store.save.assert_not_called()


def test_initializer_accepts_bounded_animated_sample_without_selecting_a_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_channel_wechat.media_probe import MediaSeed

    sample = tmp_path / "authorized-animation.dat"
    sample.write_bytes(encrypted(png(frames=2)))
    args = argparse.Namespace(
        pid=123,
        account=SCOPE.account,
        instance=SCOPE.instance,
        sample=[str(sample)],
        output=str(tmp_path / "protected.bin"),
    )
    monkeypatch.setattr(media_setup, "client_version", lambda pid: SCOPE.version)
    monkeypatch.setattr(media_setup, "client_session", lambda pid: SCOPE.session)
    monkeypatch.setattr(
        media_setup, "running_client_identity", lambda: (SCOPE.version, SCOPE.session)
    )
    reader = MagicMock()
    reader.__enter__.return_value.weixin_module.return_value = (0x10000, 4096)
    monkeypatch.setattr(media_setup, "Win32MemoryReader", lambda pid: reader)
    monkeypatch.setattr(
        media_setup, "probe_media_seed", lambda *args, **kwargs: MediaSeed(123456, 0)
    )

    def decode(data: bytes) -> bytes:
        reader.__exit__.assert_called_once()
        raise ImageDecodeError("image_animation_unsupported")

    monkeypatch.setattr(media_setup, "decode_isolated", decode)
    store = Mock()
    monkeypatch.setattr(media_setup, "MediaKeyStore", lambda path: store)

    assert media_setup.initialize(args) == 1
    store.save.assert_called_once_with(SCOPE, KEYS)


@pytest.mark.parametrize("enabled", [False, True])
def test_startup_media_failure_does_not_disable_text_or_probe_memory(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, enabled: bool
) -> None:
    from nexus_channel_wechat import __main__ as channel

    monkeypatch.setenv("NEXUS_CHANNEL_SOURCE", "wechat")
    open_source = Mock()
    monkeypatch.setattr(WechatDbSource, "open", open_source)
    identity = Mock(side_effect=AssertionError("unconfigured media must not inspect client"))
    monkeypatch.setattr(channel, "running_client_identity", identity)
    probe = Mock(side_effect=AssertionError("startup must never probe memory"))
    monkeypatch.setattr(media_setup, "Win32MemoryReader", probe)
    assert (
        channel._build_source(replace(CONFIG, vision_enabled=enabled)) is open_source.return_value
    )
    assert open_source.call_args.kwargs["image_reader"] is None
    identity.assert_not_called()
    probe.assert_not_called()
    if enabled:
        assert "media_keys_unconfigured" in caplog.text


def test_auto_refresh_runs_before_media_readers_are_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_channel_wechat import __main__ as channel

    monkeypatch.setenv("NEXUS_CHANNEL_SOURCE", "wechat")
    config = replace(
        CONFIG,
        media_key_file=str(tmp_path / "keys.dpapi"),
        media_key_auto_refresh=True,
        media_key_sample_file=str(tmp_path / "approved.dat"),
    )
    refreshed = Mock(return_value=(SCOPE, 1))
    store = Mock()
    store.load.return_value = KEYS
    opened = Mock()
    monkeypatch.setattr(channel, "initialize_current_client", refreshed)
    monkeypatch.setattr(channel, "MediaKeyStore", lambda _: store)
    monkeypatch.setattr(channel, "check_decoder", Mock())
    monkeypatch.setattr(WechatDbSource, "open", opened)

    assert channel._build_source(config) is opened.return_value

    refreshed.assert_called_once_with(
        account=config.self_wxid,
        instance=config.channel_instance_id,
        sample=config.media_key_sample_file,
        output=config.media_key_file,
    )
    store.load.assert_called_once_with(SCOPE)
    assert opened.call_args.kwargs["image_reader"] is not None


def test_auto_refresh_failure_refuses_to_start_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_channel_wechat import __main__ as channel

    monkeypatch.setenv("NEXUS_CHANNEL_SOURCE", "wechat")
    config = replace(
        CONFIG,
        media_key_file=str(tmp_path / "keys.dpapi"),
        media_key_auto_refresh=True,
        media_key_sample_file=str(tmp_path / "approved.dat"),
    )
    opened = Mock()
    monkeypatch.setattr(
        channel,
        "initialize_current_client",
        Mock(side_effect=MediaKeyError("media_setup_timeout")),
    )
    monkeypatch.setattr(channel, "check_decoder", Mock())
    monkeypatch.setattr(WechatDbSource, "open", opened)

    with pytest.raises(SystemExit) as error:
        channel._build_source(config)

    assert error.value.code == 2
    opened.assert_not_called()


def test_new_client_session_rejected_before_decrypt(tmp_path: Path) -> None:
    db, _ = local_db(tmp_path)
    reader = LocalImageReader(
        store_at(tmp_path), SCOPE, identity=lambda: (SCOPE.version, "new-session")
    )
    with pytest.raises(MediaKeyError, match="client_session_mismatch"):
        reader(db, RAW)
    db.get_message_rows_for_media.assert_not_called()


def test_ambiguous_identifier_never_guesses_or_scans_files(tmp_path: Path) -> None:
    db, _ = local_db(tmp_path)
    db.get_message_rows_for_media.return_value[0]["packed_info"] = b"a" * 32 + b"\0" + b"b" * 32
    decode = Mock()
    reader = LocalImageReader(
        store_at(tmp_path), SCOPE, identity=lambda: (SCOPE.version, SCOPE.session), decode=decode
    )
    with pytest.raises(ImageDecodeError, match="identifier_ambiguous"):
        reader(db, RAW)
    decode.assert_not_called()


@pytest.mark.parametrize("width", [5000, 5001])
def test_actual_pixel_threshold_and_long_side_limit(width: int) -> None:
    output = io.BytesIO()
    Image.new("RGB", (width, 4000), color="white").save(output, format="PNG")
    if width == 5001:
        with pytest.raises(ImageDecodeError, match="pixel_limit"):
            normalize_static(output.getvalue())
    else:
        result = normalize_static(output.getvalue())
        with Image.open(io.BytesIO(result)) as image:
            assert image.size == (4096, 3277)


def test_png_metadata_is_removed() -> None:
    from PIL.PngImagePlugin import PngInfo

    metadata = PngInfo()
    metadata.add_text("Comment", "synthetic-private-marker")
    output = io.BytesIO()
    Image.new("RGB", (16, 16)).save(output, format="PNG", pnginfo=metadata)
    result = normalize_static(output.getvalue())
    assert b"synthetic-private-marker" not in result
    with Image.open(io.BytesIO(result)) as image:
        assert not image.info


def test_output_boundary_accepts_exactly_eight_mib() -> None:
    result = run_bounded(
        [sys.executable, "-c", f"import sys; sys.stdout.buffer.write(b'x'*{MAX_BYTES})"], b""
    )
    assert len(result) == MAX_BYTES


def test_setup_parent_preserves_worker_status_without_console_window(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "media_setup",
            "--pid",
            "123",
            "--account",
            "synthetic",
            "--instance",
            "test",
            "--sample",
            "synthetic.dat",
            "--output",
            "synthetic.dpapi",
            "--authorize-runtime-read-and-save",
        ],
    )
    run = Mock(
        return_value=subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"media_keys_saved\n", stderr=b""
        )
    )
    monkeypatch.setattr(subprocess, "run", run)
    assert media_setup.main() == 0
    assert capfd.readouterr().out == "media_keys_saved\n"
    assert run.call_args.kwargs["capture_output"] is True
    assert run.call_args.kwargs["timeout"] == 30


#: 本地库 `type` 的**真实取值**：中文「文件/链接/卡片」，不是数字 49。
#: 早先按 `"49"` 判断，真机上引用解析永远不触发（而且不报错）。
_REAL_APPMSG_TYPE = "文件/链接/卡片"
_QUOTED_MD5 = "c" * 32
_QUOTED_SERVER_ID = "2801772657614415575"


def _refermsg_appmsg(kind_tag: str, body: str, *, msg_type: int, svrid: str) -> str:
    escaped = (
        body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )
    return (
        "<msg><appmsg><type>57</type><title>这个图你有何看法</title>"
        f"<refermsg><chatusr>wxid_peer</chatusr><type>{msg_type}</type>"
        f"<svrid>{svrid}</svrid><content>{escaped}</content>"
        "<createtime>1793500000</createtime></refermsg></appmsg></msg>"
    )


QUOTED_STICKER_APPMSG = _refermsg_appmsg(
    "emoji", f'<msg><emoji md5="{_QUOTED_MD5}" aeskey="k" /></msg>', msg_type=47, svrid="77"
)
QUOTED_IMAGE_APPMSG = _refermsg_appmsg(
    "img",
    f'<msg><img md5="{_QUOTED_MD5}" /></msg>',
    msg_type=3,
    svrid=_QUOTED_SERVER_ID,
)
QUOTED_VOICE_APPMSG = _refermsg_appmsg(
    "voicemsg",
    '<msg><voicemsg voicelength="1634" /></msg>',
    msg_type=34,
    svrid="1435788577468690240",
)
#: 语音消息"回复某条消息"：引用信息在 extcommoninfo 里，**只有 svrid**（实测 :591）。
VOICE_SELF_QUOTE = (
    '<msg><voicemsg endflag="1" voicelength="1634" aeskey="k" /><extcommoninfo>'
    "<refermsg><svrid>1435788577468690240</svrid><createtime>1794223850</createtime></refermsg>"
    "</extcommoninfo></msg>"
)


@pytest.mark.parametrize("msg_type", ["文件/链接/卡片", "链接", "49", "appmsg"])
def test_quoted_media_accepts_every_real_appmsg_type(msg_type: str) -> None:
    from nexus_channel_wechat.source import _quoted_media

    assert _quoted_media(QUOTED_STICKER_APPMSG, msg_type) == (
        _QUOTED_MD5,
        "表情",
        1793500000,
        "77",
    )


def test_quoted_text_reference_yields_no_media_identifier() -> None:
    from nexus_channel_wechat.source import _quoted_media

    text_appmsg = (
        "<msg><appmsg><type>57</type><title>嗯</title>"
        "<refermsg><chatusr>wxid_peer</chatusr><type>1</type>"
        "<content>纯文字</content><createtime>1793500000</createtime></refermsg></appmsg></msg>"
    )

    assert _quoted_media(text_appmsg, _REAL_APPMSG_TYPE) == ("", "", 0, "")


def test_quoted_image_keeps_server_id_for_reverse_lookup() -> None:
    """图片不能按 md5 定位（文件名不是它），所以 svrid 必须一起带走。"""
    from nexus_channel_wechat.source import _quoted_media

    assert _quoted_media(QUOTED_IMAGE_APPMSG, _REAL_APPMSG_TYPE) == (
        _QUOTED_MD5,
        "图片",
        1793500000,
        _QUOTED_SERVER_ID,
    )


def test_quoted_voice_reference_keeps_server_id_without_md5() -> None:
    from nexus_channel_wechat.source import _quoted_media

    assert _quoted_media(QUOTED_VOICE_APPMSG, _REAL_APPMSG_TYPE) == (
        "",
        "语音",
        1793500000,
        "1435788577468690240",
    )


def test_voice_message_reply_exposes_quoted_server_id() -> None:
    """实测 :591：一条语音消息本身是对某条消息的回复，引用信息只有 svrid。"""
    from nexus_channel_wechat.source import _quoted_media

    assert _quoted_media(VOICE_SELF_QUOTE, "语音") == ("", "", 1794223850, "1435788577468690240")


def quoted_sticker_db(tmp_path: Path) -> tuple[Mock, Mock]:
    db, _, _, _ = favorited_sticker_db(tmp_path, encrypted_sticker(png()))
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )
    return db, reader


def quoted_sticker_raw() -> RawMessage:
    from nexus_channel_wechat.source import _quoted_media

    md5, kind, created, server_id = _quoted_media(QUOTED_STICKER_APPMSG, _REAL_APPMSG_TYPE)
    return replace(
        RAW,
        msg_type=_REAL_APPMSG_TYPE,
        raw_content=QUOTED_STICKER_APPMSG,
        quoted_md5=md5,
        quoted_kind=kind,
        quoted_create_time=created,
        quoted_server_id=server_id,
    )


def test_local_sticker_reader_reads_quoted_sticker_by_md5(tmp_path: Path) -> None:
    db, reader = quoted_sticker_db(tmp_path)

    frames = reader.read_quoted(db, _QUOTED_MD5, chat_id=RAW.chat_id, create_time=RAW.create_time)

    with Image.open(io.BytesIO(frames[0])) as image:
        assert image.size == (64, 32)


def test_local_sticker_reader_rejects_non_md5_quoted_identifier(tmp_path: Path) -> None:
    db, reader = quoted_sticker_db(tmp_path)

    with pytest.raises(ImageDecodeError, match="sticker_identifier_invalid"):
        reader.read_quoted(db, "../../etc/passwd", chat_id=RAW.chat_id, create_time=RAW.create_time)


def test_quoted_sticker_is_attached_as_a_vision_part(tmp_path: Path) -> None:
    """回归：她当时只看到 `[引用了一个表情]`，于是回"图没带过来"。"""
    from nexus_channel_wechat.media import ImageEventMapper

    db, sticker_reader = quoted_sticker_db(tmp_path)
    source = WechatDbSource(db, quoted_reader=sticker_reader.read_quoted)
    event = ImageEventMapper(
        config=CONFIG,
        read=None,
        upload=Mock(return_value=PART),
        read_quoted=source.read_quoted_media,
    )(quoted_sticker_raw())

    parts = event["content_parts"]
    assert parts[0]["quoted_text"] == "[引用了一个表情]"
    assert parts[1]["text"] == "这个图你有何看法"
    attached = parts[-1]
    assert attached["media_ref"] == PART["media_ref"]
    assert attached["is_sticker"] is True
    assert attached["caption"].startswith("这是对方刚刚引用的一条表情")


def test_unreadable_quoted_sticker_keeps_the_placeholder() -> None:
    from nexus_channel_wechat.media import ImageEventMapper

    event = ImageEventMapper(
        config=CONFIG,
        read=None,
        upload=Mock(return_value=PART),
        read_quoted=Mock(side_effect=ImageDecodeError("image_not_available_locally")),
    )(quoted_sticker_raw())

    assert [part["type"] for part in event["content_parts"]] == ["quote", "text"]
    assert event["content_parts"][0]["quoted_text"] == "[引用了一个表情]"


def quoted_image_db(tmp_path: Path) -> tuple[Mock, LocalImageReader]:
    db, _ = local_db(tmp_path)
    db.get_image_rows = Mock(
        return_value=[
            {
                "local_id": 14315,
                "server_id": _QUOTED_SERVER_ID,
                "create_time": RAW.create_time,
                "packed_info": b"a" * 32,
            }
        ]
    )
    reader = LocalImageReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        sleep=lambda _: None,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )
    return db, reader


def test_local_image_reader_reads_quoted_image_by_server_id(tmp_path: Path) -> None:
    """回归：引用图片的正文 md5 不是文件名，只能靠 svrid 反查本地行（实测命中 :14315）。"""
    db, reader = quoted_image_db(tmp_path)

    frames = reader.read_by_server_id(
        db, _QUOTED_SERVER_ID, chat_id=RAW.chat_id, create_time=RAW.create_time
    )

    with Image.open(io.BytesIO(frames[0])) as image:
        assert image.size == (64, 32)


def test_local_image_reader_reports_missing_quoted_image(tmp_path: Path) -> None:
    db, reader = quoted_image_db(tmp_path)

    with pytest.raises(ImageDecodeError, match="image_source_missing"):
        reader.read_by_server_id(
            db, "9999999999999999999", chat_id=RAW.chat_id, create_time=RAW.create_time
        )


def test_quoted_image_is_attached_as_a_vision_part(tmp_path: Path) -> None:
    from nexus_channel_wechat.media import ImageEventMapper
    from nexus_channel_wechat.source import _quoted_media

    db, image_reader = quoted_image_db(tmp_path)
    source = WechatDbSource(db, quoted_image_reader=image_reader.read_by_server_id)
    md5, kind, created, server_id = _quoted_media(QUOTED_IMAGE_APPMSG, _REAL_APPMSG_TYPE)
    raw = replace(
        RAW,
        msg_type=_REAL_APPMSG_TYPE,
        raw_content=QUOTED_IMAGE_APPMSG,
        quoted_md5=md5,
        quoted_kind=kind,
        quoted_create_time=created,
        quoted_server_id=server_id,
    )

    event = ImageEventMapper(
        config=CONFIG,
        read=None,
        upload=Mock(return_value=PART),
        read_quoted=source.read_quoted_media,
    )(raw)

    attached = event["content_parts"][-1]
    assert attached["media_ref"] == PART["media_ref"]
    assert attached["is_sticker"] is False
    assert attached["caption"].startswith("这是对方刚刚引用的一条图片")


def test_quoted_voice_is_attached_as_transcribed_text() -> None:
    """被引用的是语音：补一句转写，而不是只留 `[引用了一条语音]`。"""
    from nexus_channel_wechat.media import ImageEventMapper
    from nexus_channel_wechat.source import _quoted_media

    md5, kind, created, server_id = _quoted_media(QUOTED_VOICE_APPMSG, _REAL_APPMSG_TYPE)
    raw = replace(
        RAW,
        msg_type=_REAL_APPMSG_TYPE,
        raw_content=QUOTED_VOICE_APPMSG,
        quoted_md5=md5,
        quoted_kind=kind,
        quoted_create_time=created,
        quoted_server_id=server_id,
    )

    event = ImageEventMapper(
        config=CONFIG,
        read=None,
        upload=None,
        read_quoted_voice=Mock(return_value="晚上一起吃饭吗"),
    )(raw)

    parts = event["content_parts"]
    assert parts[0]["quoted_text"] == "[引用了一个语音]"
    assert parts[-1]["text"] == "[对方引用的那条语音说的是] 晚上一起吃饭吗"


def test_source_resolves_quoted_voice_by_server_id() -> None:
    """svrid -> 本地语音行 -> 转写；找不到就返回空串（占位符保留）。"""
    db = Mock(
        wxid=SCOPE.account,
        account_dir="",
        get_voice_rows=Mock(
            return_value=[
                {"local_id": 588, "server_id": "1435788577468690240", "shard": "message_0.db"}
            ]
        ),
        get_message_row=Mock(
            return_value={
                "local_id": 588,
                "sender_username": "wxid_peer",
                "create_time": RAW.create_time,
                "shard": "message_0.db",
            }
        ),
    )
    transcriber = Mock(return_value="晚上一起吃饭吗")
    source = WechatDbSource(db, voice_reader=transcriber)
    raw = replace(RAW, msg_type="语音", quoted_server_id="1435788577468690240")

    assert source.read_quoted_voice(raw) == "晚上一起吃饭吗"
    assert transcriber.call_args.args[1].local_id == 588
    assert source.read_quoted_voice(replace(raw, quoted_server_id="1")) == ""


def test_quoted_image_falls_back_to_the_local_thumbnail(tmp_path: Path) -> None:
    """实测被引用的那张图本机只有 `_t.dat`（约 160px）：原图没下载，缩略图也要认。

    不认这个后缀的后果不是"慢"或"糊"，而是 she 只能说"图没带过来"——
    看得清不如看得见。
    """
    db, path = local_db(tmp_path)
    identifier = path.stem
    path.unlink()
    thumb = path.with_name(f"{identifier}_t.dat")
    thumb.write_bytes(encrypted(png()))
    db.get_image_rows = Mock(
        return_value=[
            {
                "local_id": 14315,
                "server_id": _QUOTED_SERVER_ID,
                "create_time": RAW.create_time,
                "packed_info": identifier.encode(),
            }
        ]
    )
    reader = LocalImageReader(
        store_at(tmp_path),
        SCOPE,
        decode=decode_frames_isolated,
        sleep=lambda _: None,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    frames = reader.read_by_server_id(db, _QUOTED_SERVER_ID, chat_id=RAW.chat_id)

    with Image.open(io.BytesIO(frames[0])) as image:
        assert image.size == (64, 32)


def test_link_quote_is_left_alone_without_touching_the_local_db() -> None:
    """引用的是链接/文件时没有本地素材可读——不该白扫一遍本地库，也不该改正文。"""
    from nexus_channel_wechat.media import ImageEventMapper

    reader = Mock(return_value=())
    raw = replace(
        RAW,
        msg_type=_REAL_APPMSG_TYPE,
        quoted_md5="",
        quoted_kind="链接或文件",
        quoted_server_id=_QUOTED_SERVER_ID,
    )

    event = ImageEventMapper(
        config=CONFIG, read=None, upload=Mock(return_value=PART), read_quoted=reader
    )(raw)

    reader.assert_not_called()
    assert [part["type"] for part in event["content_parts"]] == ["text"]


def test_source_read_quoted_media_skips_unreadable_kinds() -> None:
    """链接/文件/视频类引用一律不查本地库（判据在读取侧也留一道）。"""
    quoted_reader = Mock(return_value=())
    db = Mock(wxid=SCOPE.account, account_dir="")
    source = WechatDbSource(db, quoted_reader=quoted_reader)

    assert source.read_quoted_media(replace(RAW, quoted_kind="视频", quoted_server_id="1")) == ()
    assert (
        source.read_quoted_media(replace(RAW, quoted_kind="链接或文件", quoted_md5="a" * 32)) == ()
    )
    quoted_reader.assert_not_called()


def test_quoted_sticker_respects_the_vision_switch() -> None:
    """视觉关掉时，被引用的表情同样不该被读、被上传——隐私边界对引用也成立。"""
    from nexus_channel_wechat.media import ImageEventMapper

    reader = Mock(return_value=(b"synthetic",))
    upload = Mock(return_value=PART)

    event = ImageEventMapper(
        config=replace(CONFIG, vision_enabled=False),
        read=None,
        upload=upload,
        read_quoted=reader,
    )(quoted_sticker_raw())

    reader.assert_not_called()
    upload.assert_not_called()
    assert [part["type"] for part in event["content_parts"]] == ["quote", "text"]


def test_quoted_animated_sticker_reference_is_read_by_md5() -> None:
    """回归 `:599`：动图引用的 md5 只在拼接串里，按 XML 判断就整条丢掉。"""
    from nexus_channel_wechat.source import _quoted_media

    appmsg = (
        "<msg><appmsg><type>57</type><title>看看这个</title><refermsg>"
        "<type>47</type><svrid>3248729553147201374</svrid>"
        "<content>wxid_zmc0nknlz49h22:1794223851603:0:"
        + _QUOTED_MD5
        + "::0</content><createtime>1794223851</createtime></refermsg></appmsg></msg>"
    )

    assert _quoted_media(appmsg, _REAL_APPMSG_TYPE) == (
        _QUOTED_MD5,
        "表情",
        1794223851,
        "3248729553147201374",
    )


def test_quoted_animated_sticker_is_attached_as_a_vision_part(tmp_path: Path) -> None:
    from nexus_channel_wechat.media import ImageEventMapper
    from nexus_channel_wechat.source import _quoted_media

    db, sticker_reader = quoted_sticker_db(tmp_path)
    source = WechatDbSource(db, quoted_reader=sticker_reader.read_quoted)
    appmsg = (
        "<msg><appmsg><type>57</type><title>看看这个</title><refermsg>"
        "<type>47</type><svrid>3248729553147201374</svrid>"
        "<content>wxid_zmc0nknlz49h22:1794223851603:0:"
        + _QUOTED_MD5
        + "::0</content><createtime>1794223851</createtime></refermsg></appmsg></msg>"
    )
    md5, kind, created, server_id = _quoted_media(appmsg, _REAL_APPMSG_TYPE)
    raw = replace(
        RAW,
        msg_type=_REAL_APPMSG_TYPE,
        raw_content=appmsg,
        quoted_md5=md5,
        quoted_kind=kind,
        quoted_create_time=created,
        quoted_server_id=server_id,
    )

    event = ImageEventMapper(
        config=CONFIG,
        read=None,
        upload=Mock(return_value=PART),
        read_quoted=source.read_quoted_media,
    )(raw)

    parts = event["content_parts"]
    # 引用占位必须是「引用了一个表情」，而不是那一整串 wxid:毫秒:flag:md5::0。
    assert parts[0]["quoted_text"] == "[引用了一个表情]"
    assert parts[-1]["media_ref"] == PART["media_ref"]
    assert parts[-1]["is_sticker"] is True


def test_voice_that_replies_to_something_keeps_both_facts() -> None:
    """实测 `:591`：一条语音**同时**是在回复某条消息。

    早先"引用接管事件"的写法会把这条语音自己的内容吃掉——只剩一句转写，
    或者只剩占位。两件事必须都在。
    """
    from nexus_channel_wechat.media import ImageEventMapper

    raw = replace(
        RAW,
        msg_type="语音",
        text="<msg><voicemsg/></msg>",
        quoted_server_id="1435788577468690240",
        quoted_kind="",
        quoted_create_time=1794223850,
    )

    event = ImageEventMapper(
        config=CONFIG,
        read=None,
        upload=None,
        read_voice=Mock(return_value="你今晚吃了什么"),
        read_quoted_voice=Mock(return_value=""),
    )(raw)

    texts = [part.get("text") for part in event["content_parts"]]
    assert texts[0] == "[你听到的语音] 你今晚吃了什么"
    assert any("在回复某条消息" in (item or "") for item in texts)


def test_quoted_voice_transcript_is_appended_not_replacing_the_message() -> None:
    from nexus_channel_wechat.media import ImageEventMapper

    raw = replace(
        RAW,
        msg_type="语音",
        text="<msg><voicemsg/></msg>",
        quoted_server_id="1435788577468690240",
        quoted_kind="语音",
    )

    event = ImageEventMapper(
        config=CONFIG,
        read=None,
        upload=None,
        read_voice=Mock(return_value="我这边刚开完会"),
        read_quoted_voice=Mock(return_value="晚上一起吃饭吗"),
    )(raw)

    texts = [part.get("text") for part in event["content_parts"]]
    assert texts == [
        "[你听到的语音] 我这边刚开完会",
        "[对方引用的那条语音说的是] 晚上一起吃饭吗",
    ]
