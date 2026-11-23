"""导出指定 wxid 的显示名（昵称/备注），供平台回填 ``channel_identities.display_name``。

配套脚本：仓库根的 ``scripts/backfill_display_names.py``（写库，用平台 venv 跑）。
两边依赖互不相交：读微信本地库要通道 venv（psutil/zstandard/defusedxml），
写 Postgres 要平台 venv（asyncpg）。

**只读**：按 wxid 逐条 ``WHERE username=?`` 点查 contact.db，不枚举群成员、
不点界面、不改任何东西。

用法（在 ``channels/wechat_desktop`` 下）::

    uv run python scripts/export_contact_names.py --in C:/tmp/wxids.txt --out C:/tmp/names.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.source import WechatDbSource

ROOT = Path(__file__).resolve().parents[3]


def load_env() -> None:
    """注入仓库根 ``.env``（手工跑脚本时没人替我们做这一步）。"""
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return
    import os

    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="导出 wxid 的显示名")
    parser.add_argument("--in", dest="source", type=Path, required=True, help="每行一个 wxid")
    parser.add_argument("--out", type=Path, required=True)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    load_env()
    config = ChannelConfig.from_env()
    wanted = [
        line.strip()
        for line in args.source.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not wanted:
        print("没有要查的 wxid", file=sys.stderr)
        return 2

    source = WechatDbSource.open(vendor_path=config.wechatauto_path)
    found = 0
    with args.out.open("w", encoding="utf-8", newline="\n") as sink:
        for wxid in wanted:
            name = str(source._db.get_nickname(wxid) or "").strip()
            # vendor 查不到时会原样返回 wxid，那不是名字。
            if not name or name == wxid:
                continue
            sink.write(json.dumps({"wxid": wxid, "display_name": name}, ensure_ascii=False) + "\n")
            found += 1

    print(f"looked_up={len(wanted)} found={found} -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
