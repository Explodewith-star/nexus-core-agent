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
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image

from nexus_channel_wechat import media_setup
from nexus_channel_wechat.local_images import LocalImageReader
from nexus_channel_wechat.media_codec import (
    MAX_BYTES,
    ImageDecodeError,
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
        get_message_row=Mock(return_value={"local_type": 3, "packed_info": b"a" * 32}),
    )
    return db, path


def test_exact_source_to_mapper_upload_without_vendor_or_plaintext_files(tmp_path: Path) -> None:
    from nexus_channel_wechat.media import ImageEventMapper

    db, path = local_db(tmp_path)
    store = store_at(tmp_path)
    reader = LocalImageReader(store, SCOPE, identity=lambda: (SCOPE.version, SCOPE.session))
    source = WechatDbSource(db, image_reader=reader)
    upload = Mock(return_value=PART)
    event = ImageEventMapper(config=CONFIG, read=source.read_local_image, upload=upload)(RAW)
    assert event["content_parts"] == [PART]
    with Image.open(io.BytesIO(upload.call_args.args[1])) as image:
        assert image.size == (64, 32)
    db.get_message_row.assert_called_once_with(
        RAW.chat_id, RAW.local_id, local_type=3, shard=RAW.source_shard
    )
    assert list(path.parent.iterdir()) == [path]
    db.cfg_dword.assert_not_called()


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
    db.get_message_row.assert_not_called()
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


@pytest.mark.parametrize("valid", [True, False])
def test_initializer_only_saves_after_sample_validation_and_handle_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valid: bool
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
        if not valid:
            raise ImageDecodeError("image_decode_failed")
        return normalize_static(data)

    monkeypatch.setattr(media_setup, "decode_isolated", decode)
    store = Mock()
    monkeypatch.setattr(media_setup, "MediaKeyStore", lambda path: store)
    if valid:
        media_setup.initialize(args)
        store.save.assert_called_once_with(SCOPE, KEYS)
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


def test_new_client_session_rejected_before_decrypt(tmp_path: Path) -> None:
    db, _ = local_db(tmp_path)
    reader = LocalImageReader(
        store_at(tmp_path), SCOPE, identity=lambda: (SCOPE.version, "new-session")
    )
    with pytest.raises(MediaKeyError, match="client_session_mismatch"):
        reader(db, RAW)
    db.get_message_row.assert_not_called()


def test_ambiguous_identifier_never_guesses_or_scans_files(tmp_path: Path) -> None:
    db, _ = local_db(tmp_path)
    db.get_message_row.return_value["packed_info"] = b"a" * 32 + b"\0" + b"b" * 32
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
