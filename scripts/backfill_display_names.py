"""把「谁叫什么」补进 ``channel_identities.display_name``（一次性数据修复工具）。

配套脚本：``channels/wechat_desktop/scripts/export_contact_names.py``（读微信本地库，
产出 JSONL，用通道 venv 跑）。本脚本用平台 venv 跑，只负责写库。

**为什么要它**：通道在这次修复之前从来没上报过昵称，于是 28 个身份
``display_name`` 全是 NULL，群里只能渲染成「成员1/成员2」，介绍过的人
第二天就认不出来。新代码会在每个人下次说话时自动补上名字，这个脚本
只是把**已经认识的人**先补一遍，不必等他们开口。

用法::

    # 1) 只导出缺名字的 wxid（用平台库）
    uv run python scripts/backfill_display_names.py --export-wxids C:/tmp/wxids.txt
    # 2) 用通道 venv 查名字
    #    cd channels/wechat_desktop
    #    uv run python scripts/export_contact_names.py \
    #        --in C:/tmp/wxids.txt --out C:/tmp/names.jsonl
    # 3) 写回（先 dry-run 看一眼）
    uv run python scripts/backfill_display_names.py --file C:/tmp/names.jsonl --dry-run
    uv run python scripts/backfill_display_names.py --file C:/tmp/names.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def load_env() -> None:
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="回填渠道身份的显示名")
    parser.add_argument("--export-wxids", type=Path, default=None, help="只导出缺名字的 wxid")
    parser.add_argument("--file", type=Path, default=None, help="export_contact_names.py 的输出")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--database-url", default="")
    parser.add_argument("--tenant-id", default="")
    parser.add_argument("--instance-id", default="")
    return parser.parse_args()


def database_url(explicit: str) -> str:
    value = explicit or os.environ.get("NEXUS_DATABASE_URL", "")
    if not value:
        raise SystemExit("缺少 NEXUS_DATABASE_URL（或传 --database-url）")
    return value


async def export_missing(args: argparse.Namespace) -> int:
    import asyncpg

    connection = await asyncpg.connect(
        database_url(args.database_url).replace("postgresql+asyncpg://", "postgresql://")
    )
    try:
        rows = await connection.fetch(
            """
            SELECT channel_user_id
            FROM channel_identities
            WHERE ($1::text IS NULL OR tenant_id = $1)
              AND ($2::text IS NULL OR channel_instance_id = $2)
              AND (display_name IS NULL OR display_name = '')
            ORDER BY channel_user_id
            """,
            args.tenant_id or None,
            args.instance_id or None,
        )
    finally:
        await connection.close()
    target = args.export_wxids
    if target is None:
        raise SystemExit("--export-wxids 缺失")
    target.write_text("".join(f"{row['channel_user_id']}\n" for row in rows), encoding="utf-8")
    print(f"exported={len(rows)} -> {target}")
    return 0


def load_names(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as source:
        for line in source:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


async def apply_names(args: argparse.Namespace) -> int:
    import asyncpg

    path = args.file
    if path is None:
        raise SystemExit("--file 缺失")
    records = load_names(path)
    if args.dry_run:
        print(f"dry_run would_update={len(records)}")
        for record in records[:20]:
            print(f"  {record['wxid']} -> {record['display_name']}")
        return 0

    connection = await asyncpg.connect(
        database_url(args.database_url).replace("postgresql+asyncpg://", "postgresql://")
    )
    updated = 0
    try:
        for record in records:
            result = await connection.execute(
                """
                UPDATE channel_identities
                SET display_name = $1
                WHERE channel_user_id = $2
                  AND ($3::text IS NULL OR tenant_id = $3)
                  AND ($4::text IS NULL OR channel_instance_id = $4)
                  AND display_name IS DISTINCT FROM $1
                """,
                str(record["display_name"]),
                str(record["wxid"]),
                args.tenant_id or None,
                args.instance_id or None,
            )
            if result.endswith("1"):
                updated += 1
    finally:
        await connection.close()
    print(f"applied={len(records)} updated={updated}")
    return 0


def main() -> int:
    args = parse_args()
    # Windows 控制台默认 GBK：昵称里有 emoji 时 print 会直接抛 UnicodeEncodeError。
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")
    load_env()
    if args.export_wxids is not None:
        return asyncio.run(export_missing(args))
    if args.file is not None:
        return asyncio.run(apply_names(args))
    print("要么 --export-wxids，要么 --file", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
