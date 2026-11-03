from __future__ import annotations

import hashlib
import struct
from unittest.mock import MagicMock

import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from nexus_channel_wechat.media_probe import (
    MAX_READ_BYTES,
    MAX_SECTION_SIZE,
    BoundedReader,
    MediaSeed,
    ProbeError,
    Win32MemoryReader,
    decode_sticker_sample,
    decode_v2_sample,
    probe_media_seed,
)

BASE = 0x100000
PARENT = 0x200000
CONFIG = 0x300000
ACCOUNT = b"wxid_synthetic"


class FakeMemory:
    def __init__(self) -> None:
        self.image = bytearray(0x3000)
        self.image[:2] = b"MZ"
        struct.pack_into("<I", self.image, 60, 128)
        self.image[128:132] = b"PE\0\0"
        struct.pack_into("<HH", self.image, 132, 0x8664, 1)
        struct.pack_into("<H", self.image, 148, 240)
        struct.pack_into("<H", self.image, 152, 0x20B)
        self.section = 392
        struct.pack_into("<II", self.image, self.section + 8, 0x1000, 0x1000)
        struct.pack_into("<I", self.image, self.section + 36, 0xC0000040)
        self.landmark(0x1400)
        struct.pack_into("<Q", self.image, 0x1400 + 16 - 0x138, PARENT)
        self.identity = bytearray(32)
        self.identity[: len(ACCOUNT)] = ACCOUNT
        struct.pack_into("<QQ", self.identity, 16, len(ACCOUNT), 15)
        self.reads: list[tuple[int, int]] = []
        self.short = False

    def landmark(self, offset: int) -> None:
        self.image[offset : offset + 13] = b"global_config"
        struct.pack_into("<QQ", self.image, offset + 16, 13, 15)

    def read(self, address: int, size: int) -> bytes:
        self.reads.append((address, size))
        if self.short:
            return b""
        if address >= BASE and address + size <= BASE + len(self.image):
            return bytes(self.image[address - BASE : address - BASE + size])
        if (address, size) == (PARENT + 0x68, 8):
            return struct.pack("<Q", CONFIG)
        if (address, size) == (CONFIG + 0x48, 32):
            return bytes(self.identity)
        if (address, size) == (CONFIG + 0x40, 4):
            return struct.pack("<I", 12345678)
        raise AssertionError(f"Unexpected synthetic read: {address:x}, {size}")


def probe(memory: FakeMemory, *, account: str = ACCOUNT.decode()) -> MediaSeed:
    return probe_media_seed(
        memory, module_base=BASE, module_size=len(memory.image), expected_wxid=account
    )


def test_reads_only_config_seed_and_identity_not_database_secret() -> None:
    memory = FakeMemory()
    result = probe(memory)
    assert result.value == 12345678
    assert result.bytes_read == sum(size for _, size in memory.reads)
    assert not any(CONFIG + 0x2B8 <= address < CONFIG + 0x400 for address, _ in memory.reads)
    assert "12345678" not in repr(result)


def test_account_mismatch_does_not_read_seed() -> None:
    memory = FakeMemory()
    with pytest.raises(ProbeError, match=r"^account_mismatch$"):
        probe(memory, account="another_account")
    assert (CONFIG + 0x40, 4) not in memory.reads


@pytest.mark.parametrize("account", ["", "x" * 129])
def test_invalid_expected_account_performs_no_reads(account: str) -> None:
    memory = FakeMemory()
    with pytest.raises(ProbeError, match="expected_account_required"):
        probe(memory, account=account)
    assert not memory.reads


def test_duplicate_landmarks_stop_before_pointer_reads() -> None:
    memory = FakeMemory()
    memory.landmark(0x1600)
    with pytest.raises(ProbeError, match="ambiguous_landmark"):
        probe(memory)
    assert not any(address >= PARENT for address, _ in memory.reads)


def test_missing_landmark_has_no_fallback() -> None:
    memory = FakeMemory()
    memory.image[0x1400] = 0
    with pytest.raises(ProbeError, match="config_landmark_missing"):
        probe(memory)
    assert not any(address >= PARENT for address, _ in memory.reads)


@pytest.mark.parametrize(
    ("flags", "size", "rva", "error"),
    [
        (0xE0000040, 0x1000, 0x1000, "no_writable_data"),
        (0x40000040, 0x1000, 0x1000, "no_writable_data"),
        (0xC0000040, MAX_SECTION_SIZE + 1, 0x1000, "section_range_rejected"),
        (0xC0000040, 0x4000, 0x1000, "section_range_rejected"),
        (0xC0000040, 0x1000, 0, "section_range_rejected"),
    ],
)
def test_rejects_non_data_and_invalid_section_ranges(
    flags: int, size: int, rva: int, error: str
) -> None:
    memory = FakeMemory()
    struct.pack_into("<II", memory.image, memory.section + 8, size, rva)
    struct.pack_into("<I", memory.image, memory.section + 36, flags)
    with pytest.raises(ProbeError, match=error):
        probe(memory)
    assert all(size < 4096 for _, size in memory.reads)


def test_short_read_stops_immediately() -> None:
    memory = FakeMemory()
    memory.short = True
    with pytest.raises(ProbeError, match="incomplete_read"):
        probe(memory)
    assert len(memory.reads) == 1


def test_expired_budget_performs_no_remote_read() -> None:
    memory = FakeMemory()
    times = iter([0.0, 10.0])
    reader = BoundedReader(memory, clock=lambda: next(times))
    with pytest.raises(ProbeError, match="probe_timeout"):
        reader.read(BASE, 64)
    assert not memory.reads


def test_time_limit_checked_after_read() -> None:
    memory = FakeMemory()
    times = iter([0.0, 0.1, 10.1])
    reader = BoundedReader(memory, clock=lambda: next(times))
    with pytest.raises(ProbeError, match="probe_timeout"):
        reader.read(BASE, 64)
    assert len(memory.reads) == 1


def test_total_read_limit_checked_before_io() -> None:
    memory = FakeMemory()
    reader = BoundedReader(memory)
    reader.bytes_read = MAX_READ_BYTES - 1
    with pytest.raises(ProbeError, match="read_budget_exceeded"):
        reader.read(BASE, 64)
    assert not memory.reads


@pytest.mark.parametrize("address", [0, -1, 0x7FFFFFFFFFF0])
def test_invalid_pointer_performs_no_io(address: int) -> None:
    memory = FakeMemory()
    with pytest.raises(ProbeError, match="invalid_read_range"):
        BoundedReader(memory).read(address, 64)
    assert not memory.reads


def test_long_account_uses_bounded_explicit_string_read() -> None:
    memory = FakeMemory()
    account = b"wxid_synthetic_long_account"
    address = 0x400000
    struct.pack_into("<Q", memory.identity, 0, address)
    struct.pack_into("<QQ", memory.identity, 16, len(account), 31)

    class LongAccountMemory:
        def read(self, location: int, size: int) -> bytes:
            if location == address:
                assert size == len(account)
                return account
            return memory.read(location, size)

    result = probe_media_seed(
        LongAccountMemory(),
        module_base=BASE,
        module_size=len(memory.image),
        expected_wxid=account.decode(),
    )
    assert result.value == 12345678


def test_oversized_remote_account_stops_before_pointer_or_seed() -> None:
    memory = FakeMemory()
    struct.pack_into("<QQ", memory.identity, 16, 129, 255)
    with pytest.raises(ProbeError, match="account_layout_rejected"):
        probe(memory)
    assert memory.reads[-1] == (CONFIG + 0x48, 32)


def test_overlapping_sections_rejected_before_section_contents() -> None:
    memory = FakeMemory()
    struct.pack_into("<H", memory.image, 134, 2)
    start = memory.section
    memory.image[start + 40 : start + 80] = memory.image[start : start + 40]
    with pytest.raises(ProbeError, match="overlapping_sections"):
        probe(memory)
    assert all(size < 4096 for _, size in memory.reads)


def fake_kernel(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    kernel = MagicMock()
    kernel.OpenProcess.return_value = 123
    kernel.CloseHandle.return_value = True

    def load(name: str, *, use_last_error: bool) -> MagicMock:
        assert name == "kernel32" and use_last_error
        return kernel

    monkeypatch.setattr("nexus_channel_wechat.media_probe.ctypes.WinDLL", load)
    return kernel


def test_native_handle_uses_read_query_only_and_closes_on_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel = fake_kernel(monkeypatch)
    with pytest.raises(ProbeError, match="synthetic_failure"), Win32MemoryReader(42):
        raise ProbeError("synthetic_failure")
    kernel.OpenProcess.assert_called_once_with(0x0010 | 0x0400, False, 42)
    kernel.CloseHandle.assert_called_once_with(123)
    kernel.ReadProcessMemory.assert_not_called()


def test_native_handle_double_close_is_safe_and_read_after_close_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel = fake_kernel(monkeypatch)
    with Win32MemoryReader(42) as reader:
        reader.close()
        with pytest.raises(ProbeError, match="process_handle_closed"):
            reader.read(BASE, 64)
    kernel.CloseHandle.assert_called_once()
    kernel.ReadProcessMemory.assert_not_called()


def test_native_open_failure_never_reads_or_closes_invalid_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel = fake_kernel(monkeypatch)
    kernel.OpenProcess.return_value = 0
    with pytest.raises(ProbeError, match="process_open_failed"):
        Win32MemoryReader(42)
    kernel.ReadProcessMemory.assert_not_called()
    kernel.CloseHandle.assert_not_called()


def test_native_close_failure_is_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    kernel = fake_kernel(monkeypatch)
    kernel.CloseHandle.return_value = False
    with pytest.raises(ProbeError, match="process_close_failed"), Win32MemoryReader(42):
        pass


@pytest.mark.parametrize(
    ("head_size", "wrong_key_error"),
    [
        (15, "v2_padding_rejected"),
        (16, "v2_padding_rejected"),
        (17, "v2_plain_length_rejected"),
        (1024, "v2_padding_rejected"),
    ],
)
@pytest.mark.parametrize("xor_size", [0, 7])
def test_v2_decodes_all_sections_and_padding(
    head_size: int, wrong_key_error: str, xor_size: int
) -> None:
    seed = 12345678
    plain = b"x" * head_size + b"middle" + b"z" * xor_size
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plain[:head_size]) + padder.finalize()
    key = hashlib.md5(f"{seed}synthetic".encode(), usedforsecurity=False).hexdigest()[:16]
    mode = modes.ECB()  # noqa: S305 -- Synthetic WeChat V2 fixture.
    encoder = Cipher(algorithms.AES(key.encode()), mode).encryptor()
    payload = b"\x07\x08V2\x08\x07" + struct.pack("<IIB", head_size, xor_size, 0)
    payload += encoder.update(padded) + encoder.finalize() + b"middle"
    payload += bytes(value ^ (seed & 0xFF) for value in b"z" * xor_size)
    assert decode_v2_sample(payload, seed=seed, wxid="synthetic") == plain
    with pytest.raises(ProbeError, match=wrong_key_error):
        decode_v2_sample(payload, seed=seed + 1, wxid="synthetic")


@pytest.mark.parametrize("payload", [b"", b"\x07\x08V2\x08\x07" + bytes(25)])
def test_invalid_v2_container_rejected(payload: bytes) -> None:
    with pytest.raises(ProbeError):
        decode_v2_sample(payload, seed=1, wxid="synthetic")


def test_sticker_uses_local_key_and_strict_padding() -> None:
    seed = 12345678
    key = hashlib.md5(f"{seed}syntheticEMOTICON".encode(), usedforsecurity=False).digest()
    padder = padding.PKCS7(128).padder()
    padded = padder.update(b"wxgf" + bytes(77)) + padder.finalize()
    encoder = Cipher(algorithms.AES(key), modes.CBC(key)).encryptor()
    encrypted = encoder.update(padded) + encoder.finalize()
    assert decode_sticker_sample(encrypted, seed=seed, wxid="synthetic") == b"wxgf" + bytes(77)
    with pytest.raises(ProbeError, match="sticker_padding_rejected"):
        decode_sticker_sample(encrypted, seed=seed + 1, wxid="synthetic")
    with pytest.raises(ProbeError, match="sticker_sample_rejected"):
        decode_sticker_sample(encrypted[:-1], seed=seed, wxid="synthetic")
