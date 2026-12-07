"""Authenticate to external data services before the Windows launcher starts Nexus."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

HOST = "127.0.0.1"
POSTGRES_PORT = 15433
REDIS_PORT = 16380
FORWARDS = {POSTGRES_PORT: "172.30.77.2:5432", REDIS_PORT: "172.30.77.3:6379"}
ROOT = Path(__file__).resolve().parents[1]


def listens(port: int) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=0.5):
            return True
    except OSError:
        return False


def ensure_tunnel(ports: tuple[int, ...], *, check_only: bool) -> bool:
    missing = tuple(port for port in ports if not listens(port))
    if not missing:
        return True

    target = os.environ.get("NEXUS_CLOUD_SSH_TARGET", "").strip()
    if check_only or not target or sys.platform != "win32":
        print("[X] Open the Nexus SSH tunnel as shown in the deployment guide, then retry.")
        return False
    if not re.fullmatch(r"(?:[A-Za-z0-9_][A-Za-z0-9._-]*@)?[A-Za-z0-9][A-Za-z0-9._-]*", target):
        print("[X] Set NEXUS_CLOUD_SSH_TARGET to an SSH alias or user@hostname.")
        return False

    command = [
        "ssh",
        "-NT",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ConnectTimeout=12",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
    ]
    for port in missing:
        command.extend(("-L", f"{HOST}:{port}:{FORWARDS[port]}"))
    command.append(target)
    ssh_env = {
        key: value for key, value in os.environ.items() if not key.upper().startswith("NEXUS_")
    }
    try:
        process = subprocess.Popen(
            command, creationflags=subprocess.CREATE_NEW_CONSOLE, env=ssh_env
        )
    except OSError:
        print("[X] Unable to open Windows OpenSSH. Check that ssh.exe is available.")
        return False

    print("[i] Sign in in the SSH window and leave it open.", flush=True)
    deadline = time.monotonic() + 60
    while process.poll() is None and time.monotonic() < deadline:
        if all(listens(port) for port in ports):
            return True
        time.sleep(0.5)
    print("[X] SSH tunnel did not become ready. Check the SSH window and retry.")
    return False


async def check_postgres(url: str) -> bool:
    try:
        engine = create_async_engine(url, connect_args={"timeout": 5})
        try:
            async with asyncio.timeout(5), engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
        finally:
            await engine.dispose()
    except Exception as exc:
        print(f"[X] PostgreSQL connection failed ({type(exc).__name__}).")
        return False
    print("[OK] PostgreSQL authenticated.")
    return True


async def check_redis(url: str) -> bool:
    try:
        async with Redis.from_url(url, socket_connect_timeout=5, socket_timeout=5) as redis:
            await redis.ping()
    except Exception as exc:
        print(f"[X] Redis connection failed ({type(exc).__name__}).")
        return False
    print("[OK] Redis authenticated.")
    return True


async def check_services(database_url: str, redis_url: str) -> bool:
    return all(await asyncio.gather(check_postgres(database_url), check_redis(redis_url)))


def uses_tunnel(url: str, port: int) -> bool:
    endpoint = urlsplit(url)
    return endpoint.hostname in (HOST, "localhost") and endpoint.port == port


def load_channel_env() -> None:
    explicit = os.environ.get("NEXUS_CHANNEL_ENV_FILE")
    channel_root = ROOT / "channels" / "wechat_desktop"
    candidates = [channel_root / explicit] if explicit else []
    candidates.extend((channel_root / ".env", ROOT / ".env"))
    for path in candidates:
        if path.is_file():
            load_dotenv(path, override=False)
            break


async def check_platform(url: str) -> bool:
    try:
        local = urlsplit(url).hostname in {HOST, "localhost", "::1"}
        async with httpx.AsyncClient(timeout=5, trust_env=not local) as client:
            response = await client.get(f"{url.rstrip('/')}/health")
            response.raise_for_status()
            ready = response.json().get("status") == "ok"
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, AttributeError):
        ready = False
    if not ready:
        print("[X] Nexus platform is unavailable. Check NEXUS_CHANNEL_PLATFORM_URL and its tunnel.")
        return False
    print("[OK] Nexus platform health check passed.")
    return True


def check_channel(*, check_only: bool) -> int:
    load_channel_env()
    redis_url = (
        os.environ.get("NEXUS_CHANNEL_REDIS_URL")
        or os.environ.get("NEXUS_REDIS_URL")
        or "redis://127.0.0.1:6380/0"
    )
    try:
        tunneled = uses_tunnel(redis_url, REDIS_PORT)
    except ValueError:
        print("[X] Invalid WeChat channel Redis URL.")
        return 1
    if tunneled and not ensure_tunnel((REDIS_PORT,), check_only=check_only):
        return 1
    if not asyncio.run(check_redis(redis_url)):
        return 1
    if os.environ.get("NEXUS_CHANNEL_SINK") == "stdout":
        return 0
    platform_url = os.environ.get("NEXUS_CHANNEL_PLATFORM_URL") or "http://127.0.0.1:8000"
    return 0 if asyncio.run(check_platform(platform_url)) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--channel-only", action="store_true")
    args = parser.parse_args()
    if args.channel_only:
        return check_channel(check_only=args.check_only)
    database_url = os.environ.get("NEXUS_DATABASE_URL")
    redis_url = os.environ.get("NEXUS_REDIS_URL")
    if not database_url or not redis_url:
        print("[X] Both NEXUS_DATABASE_URL and NEXUS_REDIS_URL are required.")
        return 1
    try:
        ports = tuple(
            port
            for url, port in ((database_url, POSTGRES_PORT), (redis_url, REDIS_PORT))
            if uses_tunnel(url, port)
        )
    except ValueError:
        print("[X] Invalid PostgreSQL or Redis URL.")
        return 1
    if ports and not ensure_tunnel(ports, check_only=args.check_only):
        return 1
    return 0 if asyncio.run(check_services(database_url, redis_url)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
