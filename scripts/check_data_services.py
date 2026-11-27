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
from urllib.parse import urlsplit

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

HOST = "127.0.0.1"
FORWARDS = {15433: "172.30.77.2:5432", 16380: "172.30.77.3:6379"}


def listens(port: int) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=0.5):
            return True
    except OSError:
        return False


def ensure_tunnel(*, check_only: bool) -> bool:
    open_ports = [port for port in FORWARDS if listens(port)]
    if len(open_ports) == len(FORWARDS):
        return True
    if open_ports:
        print("[X] Only one tunnel port is open. Check ports 15433 and 16380, then reconnect.")
        return False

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
    for port, destination in FORWARDS.items():
        command.extend(("-L", f"{HOST}:{port}:{destination}"))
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
        if all(listens(port) for port in FORWARDS):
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    database_url = os.environ.get("NEXUS_DATABASE_URL")
    redis_url = os.environ.get("NEXUS_REDIS_URL")
    if not database_url or not redis_url:
        print("[X] Both NEXUS_DATABASE_URL and NEXUS_REDIS_URL are required.")
        return 1
    try:
        endpoints = [urlsplit(url) for url in (database_url, redis_url)]
        uses_tunnel = all(
            endpoint.hostname in (HOST, "localhost") and endpoint.port == port
            for endpoint, port in zip(endpoints, FORWARDS, strict=True)
        )
    except ValueError:
        print("[X] Invalid PostgreSQL or Redis URL.")
        return 1
    if uses_tunnel and not ensure_tunnel(check_only=args.check_only):
        return 1
    return 0 if asyncio.run(check_services(database_url, redis_url)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
