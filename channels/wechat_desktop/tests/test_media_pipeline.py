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
from PIL import Image

from nexus_channel_wechat import media_setup
from nexus_channel_wechat.local_images import LocalImageReader
from nexus_channel_wechat.local_stickers import LocalStickerReader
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


def test_local_sticker_reader_uses_account_cache_key_and_exact_message(
    tmp_path: Path,
) -> None:
    db, raw, path = local_sticker_db(tmp_path, encrypted_sticker(png()))
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=normalize_static,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    result = reader(db, raw)

    with Image.open(io.BytesIO(result)) as image:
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
        decode=normalize_static,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    result = reader(db, raw)

    with Image.open(io.BytesIO(result)) as image:
        assert image.size == (64, 32)


def test_local_sticker_reader_bounds_decompressed_group_metadata(tmp_path: Path) -> None:
    db, raw, _ = local_sticker_db(tmp_path, encrypted_sticker(png()))
    row = db.get_message_rows_for_media.return_value[0]
    row["content"] = zstandard.ZstdCompressor().compress(b"<msg>" + b" " * (64 * 1024) + b"</msg>")
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=normalize_static,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    with pytest.raises(ImageDecodeError, match="sticker_metadata_too_large"):
        reader(db, raw)


def test_local_sticker_reader_rejects_animation_without_selecting_a_frame(
    tmp_path: Path,
) -> None:
    db, raw, _ = local_sticker_db(tmp_path, encrypted_sticker(png(frames=2)))
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=normalize_static,
        identity=lambda: (SCOPE.version, SCOPE.session),
    )

    with pytest.raises(ImageDecodeError, match="image_animation_unsupported"):
        reader(db, raw)


def test_local_sticker_reader_rejects_ambiguous_current_rows(tmp_path: Path) -> None:
    db, raw, _ = local_sticker_db(tmp_path, encrypted_sticker(png()))
    db.get_message_rows_for_media.return_value.append(
        {**db.get_message_rows_for_media.return_value[0], "shard": "snapshot-other.db"}
    )
    reader = LocalStickerReader(
        store_at(tmp_path),
        SCOPE,
        decode=normalize_static,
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
    monkeypatch.setattr(media_setup.subprocess, "run", run)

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
        media_setup.subprocess,
        "run",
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
