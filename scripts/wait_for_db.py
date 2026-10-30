"""等待数据库就绪，并验证迁移可用。

用法::

    uv run python scripts/wait_for_db.py
    uv run python scripts/wait_for_db.py --timeout 60
    uv run python scripts/wait_for_db.py --upgrade     # 就绪后直接跑 alembic upgrade head

设计意图：容器刚起来时 PG 会拒绝连接，脚本化等待比在 CI 里 ``sleep 5`` 可靠。
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
import time

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from nexus.shared.infra.config import get_settings


async def probe(database_url: str) -> tuple[bool, str]:
    engine = create_async_engine(database_url, pool_pre_ping=True)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
            version = await connection.scalar(text("SHOW server_version"))
        return True, str(version)
    except Exception as exc:
        return False, str(exc).splitlines()[0][:160] if str(exc) else type(exc).__name__
    finally:
        await engine.dispose()


async def wait(database_url: str, *, deadline_seconds: float, interval: float) -> bool:
    deadline = time.monotonic() + deadline_seconds
    attempt = 0
    while time.monotonic() < deadline:
        attempt += 1
        ok, detail = await probe(database_url)
        if ok:
            print(f"[ok] 数据库就绪（第 {attempt} 次探测，PostgreSQL {detail}）")
            return True
        print(f"[..] 第 {attempt} 次探测失败：{detail}")
        await asyncio.sleep(interval)
    print(f"[!!] {deadline_seconds:.0f}s 内未就绪", file=sys.stderr)
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="等待数据库并就绪检查")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--upgrade", action="store_true", help="就绪后执行 alembic upgrade head")
    parser.add_argument("--url", default="", help="覆盖 NEXUS_DATABASE_URL")
    args = parser.parse_args(argv)

    url = args.url or get_settings().database_url
    masked = url.split("@")[-1] if "@" in url else url
    print(f"目标数据库：{masked}")

    if not asyncio.run(wait(url, deadline_seconds=args.timeout, interval=args.interval)):
        return 1

    if args.upgrade:
        print("[..] 执行 alembic upgrade head")
        result = subprocess.run(["alembic", "upgrade", "head"], check=False)
        if result.returncode != 0:
            print("[!!] 迁移失败", file=sys.stderr)
            return result.returncode
        print("[ok] 迁移完成")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
