"""Current-user protected media keys. Importing this module never reads a process."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Protocol


class MediaKeyError(ValueError):
    """Redacted, machine-readable media key failure."""


@dataclass(frozen=True)
class KeyScope:
    account: str
    instance: str
    version: str
    session: str

    def binding(self) -> bytes:
        if not self.account or not self.instance or not self.version or not self.session:
            raise MediaKeyError("media_key_scope_missing")
        return json.dumps(
            [self.account, self.instance, self.version, self.session], ensure_ascii=True
        ).encode("ascii")


@dataclass(frozen=True)
class MediaKeys:
    image: bytes = field(repr=False)
    xor: int = field(repr=False)
    sticker: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if len(self.image) != 16 or len(self.sticker) != 16 or not 0 <= self.xor <= 255:
            raise MediaKeyError("media_key_invalid")

    @classmethod
    def derive(cls, seed: int, account: str) -> MediaKeys:
        if type(seed) is not int or not 0 <= seed <= 0xFFFFFFFF or not account:
            raise MediaKeyError("media_key_seed_invalid")
        return cls(
            image=hashlib.md5(f"{seed}{account}".encode(), usedforsecurity=False)
            .hexdigest()[:16]
            .encode("ascii"),
            xor=seed & 0xFF,
            sticker=hashlib.md5(
                f"{seed}{account}EMOTICON".encode(), usedforsecurity=False
            ).digest(),
        )


class KeyProtection(Protocol):
    def protect(self, data: bytes, binding: bytes) -> bytes: ...
    def unprotect(self, data: bytes, binding: bytes) -> bytes: ...
    def restrict(self, path: Path) -> None: ...


class CurrentUserProtection:
    @staticmethod
    def _module(name: str) -> ModuleType:
        if os.name != "nt":
            raise MediaKeyError("media_keys_windows_required")
        return importlib.import_module(name)

    def protect(self, data: bytes, binding: bytes) -> bytes:
        crypt = self._module("win32crypt")
        windows_error = self._module("pywintypes").error
        try:
            # No LOCAL_MACHINE flag; UI is forbidden.
            protected = crypt.CryptProtectData(data, None, binding, None, None, 1)
            return bytes(protected)
        except (OSError, windows_error):
            raise MediaKeyError("media_key_protect_failed") from None

    def unprotect(self, data: bytes, binding: bytes) -> bytes:
        crypt = self._module("win32crypt")
        windows_error = self._module("pywintypes").error
        try:
            _, plaintext = crypt.CryptUnprotectData(data, binding, None, None, 1)
            return bytes(plaintext)
        except (OSError, windows_error):
            raise MediaKeyError("media_key_unprotect_failed") from None

    def restrict(self, path: Path) -> None:
        security = self._module("win32security")
        api = self._module("win32api")
        constants = self._module("win32con")
        access = self._module("ntsecuritycon")
        windows_error = self._module("pywintypes").error
        try:
            token = security.OpenProcessToken(api.GetCurrentProcess(), constants.TOKEN_QUERY)
            try:
                sid = security.GetTokenInformation(token, security.TokenUser)[0]
            finally:
                token.Close()
            acl = security.ACL()
            acl.AddAccessAllowedAce(security.ACL_REVISION, access.FILE_ALL_ACCESS, sid)
            security.SetNamedSecurityInfo(
                str(path),
                security.SE_FILE_OBJECT,
                security.DACL_SECURITY_INFORMATION | security.PROTECTED_DACL_SECURITY_INFORMATION,
                None,
                None,
                acl,
                None,
            )
        except (OSError, windows_error):
            raise MediaKeyError("media_key_acl_failed") from None


def _reject_link(path: Path) -> None:
    for candidate in (path, *path.parents):
        if candidate.is_symlink() or candidate.is_junction():
            raise MediaKeyError("media_key_link_rejected")


class MediaKeyStore:
    def __init__(self, path: Path, *, protection: KeyProtection | None = None) -> None:
        self.path = path
        self._protection = protection or CurrentUserProtection()

    def save(self, scope: KeyScope, keys: MediaKeys) -> None:
        binding = scope.binding()
        plaintext = json.dumps(
            {
                "format": 1,
                "binding": binding.decode("ascii"),
                "image": keys.image.hex(),
                "xor": keys.xor,
                "sticker": keys.sticker.hex(),
            }
        ).encode("ascii")
        encrypted = self._protection.protect(plaintext, binding)
        _reject_link(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _reject_link(self.path)
        fd, name = tempfile.mkstemp(prefix=".media-key-", dir=self.path.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as file:
                self._protection.restrict(temporary)
                file.write(encrypted)
                file.flush()
                os.fsync(file.fileno())
            _reject_link(self.path)
            os.replace(temporary, self.path)
        except OSError:
            raise MediaKeyError("media_key_write_failed") from None
        finally:
            temporary.unlink(missing_ok=True)

    def load(self, scope: KeyScope) -> MediaKeys:
        binding = scope.binding()
        _reject_link(self.path)
        try:
            with self.path.open("rb") as file:
                encrypted = file.read(65537)
        except OSError:
            raise MediaKeyError("media_key_file_unavailable") from None
        if not encrypted or len(encrypted) > 65536:
            raise MediaKeyError("media_key_file_invalid")
        self._protection.restrict(self.path)
        plaintext = self._protection.unprotect(encrypted, binding)
        try:
            payload = json.loads(plaintext)
            if (
                not isinstance(payload, dict)
                or type(payload.get("format")) is not int
                or payload.get("format") != 1
                or payload.get("binding") != binding.decode("ascii")
                or type(payload.get("xor")) is not int
            ):
                raise ValueError
            return MediaKeys(
                image=bytes.fromhex(payload["image"]),
                xor=payload["xor"],
                sticker=bytes.fromhex(payload["sticker"]),
            )
        except (ValueError, KeyError, TypeError):
            raise MediaKeyError("media_key_payload_invalid") from None
