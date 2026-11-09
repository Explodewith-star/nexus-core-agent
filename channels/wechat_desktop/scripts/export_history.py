"""导出微信本地库的历史消息为 JSONL（给平台侧的回填脚本用）。

为什么拆成两个脚本：读本地库要通道 venv（psutil/zstandard/defusedxml），写
Postgres 要平台 venv（asyncpg）。两边依赖互不相交，硬塞进一个 venv 只会让
某一边的锁文件变脏。

用法（在 `channels/wechat_desktop` 下）::

    uv run python scripts/export_history.py --days 30 --out C:/tmp/history.jsonl

只读：不联网、不读媒体、不点 UI。图片/表情/语音消息按通道既有规则映射成
``[图片]`` 之类的占位文本（与历史渲染一致），不会尝试解密媒体。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.mapper import to_canonical_event
from nexus_channel_wechat.source import WechatDbSource


def load_env() -> None:
    """把仓库根的 `.env` 注入环境变量。

    生产由 `start-nexus.bat` 负责这一步，而"手工跑脚本"没有它——
    少了它 ``ChannelConfig.from_env()`` 读到的白名单是空的，脚本会直接拒绝执行。
    用 ``setdefault``：命令行显式给的环境变量优先。
    """
    env_file = Path(__file__).resolve().parents[3] / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="导出微信本地历史消息为 JSONL")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--messages-per-chat", type=int, default=5000)
    parser.add_argument("--chats", default="", help="逗号分隔；默认用通道白名单")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    load_env()
    config = ChannelConfig.from_env()
    wanted = (
        {item.strip() for item in args.chats.split(",") if item.strip()}
        if args.chats
        else set(config.whitelist)
    )
    if not wanted:
        print("白名单为空：配 NEXUS_CHANNEL_WHITELIST 或用 --chats", file=sys.stderr)
        return 2

    source = WechatDbSource.open(vendor_path=config.wechatauto_path)
    cutoff = datetime.now(UTC) - timedelta(days=max(1, args.days))
    written = 0
    per_chat: dict[str, int] = {}
    with args.out.open("w", encoding="utf-8", newline="\n") as sink:
        for session in source._db.get_sessions(limit=200):
            chat_id = str(session.get("username") or "")
            if not chat_id or chat_id not in wanted:
                continue
            rows = source._db.get_messages(chat_id, limit=args.messages_per_chat)
            is_group = chat_id.endswith("@chatroom")
            chat_name = str(session.get("remark") or session.get("nick_name") or chat_id)
            for row in rows:
                created = int(row.get("create_time") or 0)
                if not created:
                    continue
                occurred_at = datetime.fromtimestamp(created, UTC)
                if occurred_at < cutoff:
                    continue
                raw = source._to_raw(row, chat_id=chat_id, chat_name=chat_name, is_group=is_group)
                event = to_canonical_event(raw, config=config)
                record = {
                    "message_id": event["message"]["message_id"],
                    "conversation_id": chat_id,
                    "channel_sequence": raw.local_id,
                    "sender": event["sender"]["channel_user_id"],
                    "parts": event["content_parts"],
                    "occurred_at": event["occurred_at"],
                    "title": chat_name,
                    "kind": "group" if is_group else "direct",
                }
                sink.write(json.dumps(record, ensure_ascii=False) + "\n")
                written += 1
                per_chat[chat_id] = per_chat.get(chat_id, 0) + 1

    print(f"records={written} chats={len(per_chat)} -> {args.out}")
    for chat_id, count in sorted(per_chat.items()):
        print(f"  {chat_id}: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
