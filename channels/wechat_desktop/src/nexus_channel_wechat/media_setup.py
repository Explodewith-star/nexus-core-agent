"""Explicit, supervised media-key initialization. Never invoked by channel startup."""

from __future__ import annotations

import argparse
import importlib
import subprocess
import sys
from pathlib import Path

import psutil

from nexus_channel_wechat.media_codec import (
    MAX_BYTES,
    ImageDecodeError,
    decode_isolated,
    decrypt_image,
)
from nexus_channel_wechat.media_keys import KeyScope, MediaKeyError, MediaKeys, MediaKeyStore
from nexus_channel_wechat.media_probe import ProbeError, Win32MemoryReader, probe_media_seed

SUPPORTED_VERSION = "4.1.15.56"


def client_version(pid: int) -> str:
    if sys.platform != "win32":
        raise MediaKeyError("media_keys_windows_required")
    windows_error = importlib.import_module("pywintypes").error
    try:
        process = psutil.Process(pid)
        if process.name().lower() != "weixin.exe":
            raise MediaKeyError("media_client_identity_mismatch")
        api = importlib.import_module("win32api")
        info = api.GetFileVersionInfo(process.exe(), "\\")
        high, low = info["FileVersionMS"], info["FileVersionLS"]
        return f"{high >> 16}.{high & 65535}.{low >> 16}.{low & 65535}"
    except (OSError, psutil.Error, windows_error):
        raise MediaKeyError("media_client_version_unavailable") from None


def client_session(pid: int) -> str:
    try:
        return f"{pid}:{psutil.Process(pid).create_time():.6f}"
    except psutil.Error:
        raise MediaKeyError("media_client_session_unavailable") from None


def running_client_identity() -> tuple[str, str]:
    versions: set[str] = set()
    candidates: list[tuple[float, int]] = []
    try:
        for process in psutil.process_iter(["name", "pid"]):
            if str(process.info["name"]).lower() == "weixin.exe":
                versions.add(client_version(process.pid))
                candidates.append((process.create_time(), process.pid))
    except psutil.Error:
        raise MediaKeyError("media_client_version_unavailable") from None
    if len(versions) != 1:
        raise MediaKeyError("media_client_version_ambiguous")
    _, main_pid = min(candidates)
    return versions.pop(), client_session(main_pid)


def initialize(args: argparse.Namespace) -> int:
    version = client_version(args.pid)
    if version != SUPPORTED_VERSION:
        raise MediaKeyError("media_client_version_unsupported")
    session = client_session(args.pid)
    if running_client_identity() != (version, session):
        raise MediaKeyError("media_main_process_required")
    scope = KeyScope(args.account, args.instance, version, session)
    scope.binding()
    sample_args = args.sample if isinstance(args.sample, list) else [args.sample]
    if not 1 <= len(sample_args) <= 2:
        raise MediaKeyError("media_sample_count_invalid")
    samples: list[bytes] = []
    for sample_path in sample_args:
        with Path(sample_path).open("rb") as file:
            sample = file.read(MAX_BYTES + 1)
        if not 31 <= len(sample) <= MAX_BYTES or not sample.startswith(b"\x07\x08V2\x08\x07"):
            raise MediaKeyError("media_sample_v2_required")
        samples.append(sample)
    with Win32MemoryReader(args.pid) as reader:
        module_base, module_size = reader.weixin_module()
        seed = probe_media_seed(
            reader, module_base=module_base, module_size=module_size, expected_wxid=args.account
        )
    keys = MediaKeys.derive(seed.value, args.account)
    del seed
    validated = 0
    last_error: ImageDecodeError | None = None
    for sample in samples:
        try:
            decode_isolated(decrypt_image(sample, keys))
        except ImageDecodeError as error:
            if str(error) != "image_animation_unsupported":
                last_error = error
                continue
        validated += 1
    if not validated:
        raise last_error or ImageDecodeError("image_decode_failed")
    if running_client_identity() != (version, session):
        raise MediaKeyError("media_client_changed")
    MediaKeyStore(Path(args.output)).save(scope, keys)
    return validated


def main() -> int:
    parser = argparse.ArgumentParser(description="Explicit local media-key initialization")
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--account", required=True)
    parser.add_argument("--instance", required=True)
    parser.add_argument(
        "--sample",
        required=True,
        action="append",
        help="One or two authorized local V2 image files; may be supplied twice",
    )
    parser.add_argument("--output", required=True, help="DPAPI encrypted key file")
    parser.add_argument("--authorize-runtime-read-and-save", action="store_true", required=True)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.worker:
        try:
            result = subprocess.run(  # noqa: S603 -- Same module, explicit operator arguments.
                [
                    sys.executable,
                    "-m",
                    "nexus_channel_wechat.media_setup",
                    *sys.argv[1:],
                    "--worker",
                ],
                timeout=30,
                check=False,
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
        except subprocess.TimeoutExpired:
            print("media_setup_timeout", file=sys.stderr)
            return 2
        sys.stdout.buffer.write(result.stdout)
        sys.stderr.buffer.write(result.stderr)
        return result.returncode
    try:
        verified = initialize(args)
    except (MediaKeyError, ImageDecodeError, ProbeError, OSError, psutil.Error) as error:
        print(
            str(error)
            if isinstance(error, (MediaKeyError, ImageDecodeError, ProbeError))
            else "media_setup_failed",
            file=sys.stderr,
        )
        return 2
    print(f"media_keys_saved verified_samples={verified}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
