"""Opt-in runtime probe; importing this module never reads process memory."""

from __future__ import annotations

import ctypes
import struct
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import Protocol

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from nexus_channel_wechat.media_codec import ImageDecodeError, decrypt_image
from nexus_channel_wechat.media_keys import MediaKeys

LANDMARK = b"global_config"
MAX_MODULE_SIZE = 512 * 1024 * 1024
MAX_SECTION_SIZE = 16 * 1024 * 1024
MAX_READ_BYTES = 32 * 1024 * 1024
MAX_SECONDS = 10.0
MIN_ADDRESS = 0x10000
MAX_ADDRESS = 0x800000000000


class ProbeError(RuntimeError):
    """Fixed diagnostic codes only; never include remote bytes or identities."""


class MemoryReader(Protocol):
    def read(self, address: int, size: int) -> bytes: ...


def decode_v2_sample(data: bytes, *, seed: int, wxid: str) -> bytes:
    """Decrypt one bounded V2 sample, without loading or exporting pixels."""
    if not 31 <= len(data) <= 8 * 1024 * 1024 or data[:6] != b"\x07\x08V2\x08\x07":
        raise ProbeError("v2_sample_rejected")
    try:
        return decrypt_image(data, MediaKeys.derive(seed, wxid))
    except ImageDecodeError as error:
        code = {
            "image_container_invalid": "v2_lengths_rejected",
            "image_padding_invalid": "v2_padding_rejected",
            "image_plain_length_invalid": "v2_plain_length_rejected",
        }.get(str(error), "v2_sample_rejected")
        raise ProbeError(code) from None


def decode_sticker_sample(data: bytes, *, seed: int, wxid: str) -> bytes:
    """Local cache key, deliberately not the per-sticker CDN key."""
    if not data or len(data) > 8 * 1024 * 1024 or len(data) % 16:
        raise ProbeError("sticker_sample_rejected")
    key = MediaKeys.derive(seed, wxid).sticker
    decoder = Cipher(algorithms.AES(key), modes.CBC(key)).decryptor()
    padded = decoder.update(data) + decoder.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    try:
        return unpadder.update(padded) + unpadder.finalize()
    except ValueError:
        raise ProbeError("sticker_padding_rejected") from None


@dataclass(frozen=True, repr=False)
class MediaSeed:
    value: int = field(repr=False)
    bytes_read: int

    def __repr__(self) -> str:
        return "MediaSeed(<redacted>)"


class BoundedReader:
    def __init__(
        self, source: MemoryReader, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._source = source
        self._clock = clock
        self._deadline = clock() + MAX_SECONDS
        self.bytes_read = 0

    def check_time(self) -> None:
        if self._clock() >= self._deadline:
            raise ProbeError("probe_timeout")

    def read(self, address: int, size: int) -> bytes:
        self.check_time()
        if size <= 0 or not MIN_ADDRESS <= address < address + size <= MAX_ADDRESS:
            raise ProbeError("invalid_read_range")
        if size > MAX_SECTION_SIZE or self.bytes_read + size > MAX_READ_BYTES:
            raise ProbeError("read_budget_exceeded")
        self.bytes_read += size
        data = self._source.read(address, size)
        self.check_time()
        if len(data) != size:
            raise ProbeError("incomplete_read")
        return data


def _writable_sections(reader: BoundedReader, base: int, module_size: int) -> list[tuple[int, int]]:
    if not 4096 <= module_size <= MAX_MODULE_SIZE:
        raise ProbeError("module_size_rejected")
    dos = reader.read(base, 64)
    offset = struct.unpack_from("<I", dos, 60)[0]
    if dos[:2] != b"MZ" or not 64 <= offset <= min(module_size - 24, 1024 * 1024):
        raise ProbeError("invalid_pe_header")
    header = reader.read(base + offset, 24)
    machine, count = struct.unpack_from("<HH", header, 4)
    optional_size = struct.unpack_from("<H", header, 20)[0]
    if (
        header[:4] != b"PE\0\0"
        or machine != 0x8664
        or not 1 <= count <= 96
        or not 112 <= optional_size <= 4096
        or offset + 24 + optional_size + count * 40 > module_size
    ):
        raise ProbeError("unsupported_pe_layout")
    optional = reader.read(base + offset + 24, optional_size)
    if struct.unpack_from("<H", optional)[0] != 0x20B:
        raise ProbeError("unsupported_pe_layout")
    sections = reader.read(base + offset + 24 + optional_size, count * 40)
    ranges: list[tuple[int, int]] = []
    for index in range(count):
        start = index * 40
        size, rva = struct.unpack_from("<II", sections, start + 8)
        flags = struct.unpack_from("<I", sections, start + 36)[0]
        # Committed readable/writable data only; never executable sections.
        if flags & 0xC0000000 != 0xC0000000 or flags & 0x20000000:
            continue
        if not 0 < size <= MAX_SECTION_SIZE or rva < 4096 or rva + size > module_size:
            raise ProbeError("section_range_rejected")
        if any(rva < other + length and other < rva + size for other, length in ranges):
            raise ProbeError("overlapping_sections")
        ranges.append((rva, size))
    if not ranges:
        raise ProbeError("no_writable_data")
    return ranges


def probe_media_seed(
    source: MemoryReader,
    *,
    module_base: int,
    module_size: int,
    expected_wxid: str,
    clock: Callable[[], float] = time.monotonic,
) -> MediaSeed:
    """Follow one known config layout; stop on ambiguity or version mismatch."""
    expected = expected_wxid.encode("utf-8")
    if not expected or len(expected) > 128:
        raise ProbeError("expected_account_required")
    reader = BoundedReader(source, clock=clock)
    candidates: list[int] = []
    for rva, size in _writable_sections(reader, module_base, module_size):
        data = reader.read(module_base + rva, size)
        position = data.find(LANDMARK)
        while position >= 0:
            reader.check_time()
            if (
                position % 8 == 0
                and position + 32 <= len(data)
                and struct.unpack_from("<Q", data, position + 16)[0] == len(LANDMARK)
                and struct.unpack_from("<Q", data, position + 24)[0] == 15
            ):
                candidates.append(module_base + rva + position)
                if len(candidates) > 1:
                    raise ProbeError("ambiguous_landmark")
            position = data.find(LANDMARK, position + 1)
    if not candidates:
        raise ProbeError("config_landmark_missing")
    # Existing vendor layout, deliberately no offset guessing/fallback.
    pointer_address = candidates[0] + 16 - 0x138
    if not module_base <= pointer_address <= module_base + module_size - 8:
        raise ProbeError("config_pointer_outside_module")
    parent = struct.unpack("<Q", reader.read(pointer_address, 8))[0]
    config = struct.unpack("<Q", reader.read(parent + 0x68, 8))[0]
    identity = reader.read(config + 0x48, 32)
    length, capacity = struct.unpack_from("<QQ", identity, 16)
    if not 0 < length <= 128 or capacity < length:
        raise ProbeError("account_layout_rejected")
    if capacity == 15 and length <= 15:
        actual = identity[:length]
    elif capacity > 15:
        address = struct.unpack_from("<Q", identity)[0]
        actual = reader.read(address, length)
    else:
        raise ProbeError("account_layout_rejected")
    if actual != expected:
        raise ProbeError("account_mismatch")
    seed = struct.unpack("<I", reader.read(config + 0x40, 4))[0]
    return MediaSeed(value=seed, bytes_read=reader.bytes_read)


class Win32MemoryReader:
    """Explicit PID only, query/read rights only, no UI or vendor initialization."""

    def __init__(self, pid: int) -> None:
        if sys.platform != "win32" or ctypes.sizeof(ctypes.c_void_p) != 8 or pid <= 0:
            raise ProbeError("windows_x64_pid_required")
        from ctypes import wintypes

        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._kernel.OpenProcess.restype = wintypes.HANDLE
        self._kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel.CloseHandle.restype = wintypes.BOOL
        self._kernel.ReadProcessMemory.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        self._kernel.ReadProcessMemory.restype = wintypes.BOOL
        self._handle = self._kernel.OpenProcess(0x0010 | 0x0400, False, pid)
        if not self._handle:
            raise ProbeError("process_open_failed")
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if not self._kernel.CloseHandle(self._handle):
                raise ProbeError("process_close_failed")

    def __enter__(self) -> Win32MemoryReader:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def read(self, address: int, size: int) -> bytes:
        if self._closed:
            raise ProbeError("process_handle_closed")
        output = ctypes.create_string_buffer(size)
        count = ctypes.c_size_t()
        if not self._kernel.ReadProcessMemory(
            self._handle, ctypes.c_void_p(address), output, size, ctypes.byref(count)
        ):
            raise ProbeError("process_read_failed")
        return output.raw[: count.value]

    def weixin_module(self) -> tuple[int, int]:
        from ctypes import wintypes

        query = self._kernel.QueryFullProcessImageNameW
        query.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        query.restype = wintypes.BOOL
        path = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(path))
        if not query(self._handle, 0, path, ctypes.byref(length)):
            raise ProbeError("process_identity_unavailable")
        if PureWindowsPath(path.value).name.lower() != "weixin.exe":
            raise ProbeError("process_identity_mismatch")
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        enum = psapi.EnumProcessModulesEx
        enum.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.DWORD,
        ]
        enum.restype = wintypes.BOOL
        name = psapi.GetModuleBaseNameW
        name.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD]
        name.restype = wintypes.DWORD

        class ModuleInfo(ctypes.Structure):
            _fields_ = [
                ("base", ctypes.c_void_p),
                ("size", wintypes.DWORD),
                ("entry", ctypes.c_void_p),
            ]

        info = psapi.GetModuleInformation
        info.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            ctypes.POINTER(ModuleInfo),
            wintypes.DWORD,
        ]
        info.restype = wintypes.BOOL
        modules = (ctypes.c_void_p * 2048)()
        needed = wintypes.DWORD()
        if not enum(self._handle, modules, ctypes.sizeof(modules), ctypes.byref(needed), 3):
            raise ProbeError("module_query_failed")
        if needed.value > ctypes.sizeof(modules) or needed.value % ctypes.sizeof(ctypes.c_void_p):
            raise ProbeError("module_list_rejected")
        found: list[tuple[int, int]] = []
        for module in modules[: needed.value // ctypes.sizeof(ctypes.c_void_p)]:
            buffer = ctypes.create_unicode_buffer(260)
            if not name(self._handle, module, buffer, len(buffer)):
                raise ProbeError("module_identity_unavailable")
            if buffer.value.lower() == "weixin.dll":
                details = ModuleInfo()
                if not info(self._handle, module, ctypes.byref(details), ctypes.sizeof(details)):
                    raise ProbeError("module_query_failed")
                found.append((int(details.base or 0), int(details.size)))
        if len(found) != 1:
            raise ProbeError("weixin_module_not_unique")
        return found[0]
