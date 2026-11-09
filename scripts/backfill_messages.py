"""把导出的历史 JSONL 补写回平台库（一次性数据修复工具）。

配套脚本：``channels/wechat_desktop/scripts/export_history.py``（读微信本地库，
产出 JSONL，用通道 venv 跑）。本脚本用平台 venv 跑，只负责写库。

**为什么需要它**：``messages`` / ``conversations`` 丢了（误跑集成测试、换库、
迁移）时，历史对话会整段消失。补写之后：

* 历史重新可见（``recent_messages`` 有内容）；
* ``embeddings`` 里还活着的向量按 ``object_id == f"{chat_id}:{local_id}"``
  **自动复活**，不需要重新花钱嵌入；
* ``memory_candidates`` / ``fact_records`` 的来源链接回去，长期记忆重新注入。

**必须写 ``chat_actions``**：那张表兼作"这条消息决策过没有"的标记，自动回复
桥接靠 ``NOT EXISTS`` 判断。漏写会让 30 天前的消息被当成新消息反复回复。

用法::

    uv run python scripts/backfill_messages.py --file C:/tmp/history.jsonl --dry-run
    uv run python scripts/backfill_messages.py --file C:/tmp/history.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

#: 与 ``ParticipationReason.HISTORY_BACKFILL`` 同一个码。这里写字符串而不是
#: import 枚举，是为了让这个运维脚本只依赖 asyncpg（平台 venv 里的最小集合）。
HISTORY_BACKFILL = "history_backfill"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="回填历史消息到平台库")
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--only-message-ids",
        type=Path,
        default=None,
        help="只回填这些 message_id（每行一个）；用于精准修复个别来源",
    )
    parser.add_argument("--tenant-id", default="")
    parser.add_argument("--instance-id", default="")
    parser.add_argument("--workspace-id", default="")
    parser.add_argument("--database-url", default="")
    return parser.parse_args()


def load_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as source:
        for line in source:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


async def write(
    records: list[dict[str, Any]],
    *,
    database_url: str,
    tenant_id: str,
    instance_id: str,
    workspace_id: str,
    dry_run: bool,
) -> dict[str, int]:
    import asyncpg

    counts = {"conversations": 0, "messages": 0, "actions": 0, "embeddings_reused": 0}
    connection = await asyncpg.connect(
        database_url.replace("postgresql+asyncpg://", "postgresql://")
    )
    try:
        async with connection.transaction():
            for record in records:
                occurred_at = datetime.fromisoformat(record["occurred_at"])
                reused = await connection.fetchval(
                    "SELECT 1 FROM embeddings WHERE object_type='message' AND object_id=$1",
                    record["message_id"],
                )
                if reused:
                    counts["embeddings_reused"] += 1
                if dry_run:
                    continue
                inserted = await connection.execute(
                    "INSERT INTO conversations "
                    "(conversation_id, tenant_id, workspace_id, channel_type, "
                    " channel_instance_id, kind, title, message_count, last_sequence, "
                    " last_activity_at, state, version) "
                    "VALUES ($1,$2,$3,'wechat_desktop',$4,$5,$6,0,NULL,$7,'{}'::jsonb,0) "
                    "ON CONFLICT (conversation_id) DO NOTHING",
                    record["conversation_id"],
                    tenant_id,
                    workspace_id or None,
                    instance_id or "wx-1",
                    record["kind"],
                    record["title"],
                    occurred_at,
                )
                if inserted.endswith("1"):
                    counts["conversations"] += 1
                inserted = await connection.execute(
                    "INSERT INTO messages "
                    "(message_id, conversation_id, channel_sequence, "
                    " sender_channel_user_id, content, occurred_at) "
                    "VALUES ($1,$2,$3,$4,$5::jsonb,$6) "
                    "ON CONFLICT (message_id) DO NOTHING",
                    record["message_id"],
                    record["conversation_id"],
                    record["channel_sequence"],
                    record["sender"],
                    json.dumps({"parts": record["parts"]}, ensure_ascii=False),
                    occurred_at,
                )
                if inserted.endswith("1"):
                    counts["messages"] += 1
                inserted = await connection.execute(
                    "INSERT INTO chat_actions "
                    "(tenant_id, conversation_id, kind, target_message_id, "
                    " reason_code, cost_micro_usd, occurred_at, created_at, model_reason) "
                    "SELECT $1,$2,'no_reply',$3,$4,0,$5,$5,NULL "
                    "WHERE NOT EXISTS (SELECT 1 FROM chat_actions "
                    "  WHERE conversation_id=$2 AND target_message_id=$3)",
                    tenant_id,
                    record["conversation_id"],
                    record["message_id"],
                    HISTORY_BACKFILL,
                    occurred_at,
                )
                if inserted.endswith("1"):
                    counts["actions"] += 1
            if not dry_run:
                await connection.execute(
                    "UPDATE conversations c SET "
                    " message_count = sub.total, "
                    " last_sequence = sub.last_sequence, "
                    " last_activity_at = sub.last_at "
                    "FROM (SELECT conversation_id, count(*) AS total, "
                    "        max(channel_sequence) AS last_sequence, "
                    "        max(occurred_at) AS last_at "
                    "      FROM messages GROUP BY conversation_id) sub "
                    "WHERE c.conversation_id = sub.conversation_id"
                )
    finally:
        await connection.close()
    return counts


def resolve(name: str, default: str) -> str:
    """环境变量 → `.env` → 默认值。不 import 平台 settings，避免多引一层。"""
    if os.environ.get(name):
        return os.environ[name]
    env_file = ROOT / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip()
    return default


def main() -> int:
    args = parse_args()
    records = load_records(args.file)
    if args.only_message_ids is not None:
        wanted = {
            line.strip()
            for line in args.only_message_ids.read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
        records = [record for record in records if record["message_id"] in wanted]
    print(f"records={len(records)}")
    database_url = args.database_url or resolve("NEXUS_DATABASE_URL", "")
    if not database_url:
        print("缺少 NEXUS_DATABASE_URL")
        return 2
    counts = asyncio.run(
        write(
            records,
            database_url=database_url,
            tenant_id=args.tenant_id or resolve("NEXUS_CHANNEL_TENANT_ID", "t1"),
            instance_id=args.instance_id or resolve("NEXUS_CHANNEL_INSTANCE_ID", "wx-1"),
            workspace_id=args.workspace_id or resolve("NEXUS_CHANNEL_WORKSPACE_ID", "w1"),
            dry_run=args.dry_run,
        )
    )
    print(
        "conversations={conversations} messages={messages} actions={actions} "
        "embeddings_reused={embeddings_reused}".format(**counts)
    )
    if args.dry_run:
        print("dry-run：未写入任何数据")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
