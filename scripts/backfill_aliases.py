"""把历史消息里出现过的「介绍」补进 ``person_aliases``（一次性数据修复工具）。

**为什么要它**：认人改成"消息落库即学"是 2026-11-23 才上线的。此前系统对
「我是松洋，你也可以叫我孬蛋」「这是萝莉 你可以叫他少萝 @茶云」这类介绍
**一条都没记住**（`person_aliases` 建表以来 0 行），所以上线后问「少萝是谁」
仍然查不到——那是历史欠账，不是新链路的问题。

规则与运行时**完全同源**（`domain/alias.py` 的 `introduced_aliases` /
`self_aliases` / `equivalent_pairs`），这里只负责把旧消息过一遍：
自报绑到说话人、介绍绑到本条消息唯一被 @ 的人（@ 了两个人就跳过，不猜）。

用法::

    uv run python scripts/backfill_aliases.py --days 30 --dry-run
    uv run python scripts/backfill_aliases.py --days 30
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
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
    parser = argparse.ArgumentParser(description="回填历史介绍里出现过的称呼")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--database-url", default="")
    parser.add_argument("--out", type=Path, default=None, help="把命中明细写成 JSONL")
    return parser.parse_args()


def database_url(explicit: str) -> str:
    value = explicit or os.environ.get("NEXUS_DATABASE_URL", "")
    if not value:
        raise SystemExit("缺少 NEXUS_DATABASE_URL（或传 --database-url）")
    return value


async def load_rows(url: str, days: int) -> list[dict[str, Any]]:
    import asyncpg

    connection = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        rows = await connection.fetch(
            """
            SELECT message_id, conversation_id, sender_channel_user_id,
                   occurred_at, content
            FROM messages
            WHERE occurred_at >= $1
              AND NOT memory_learning_blocked
            ORDER BY occurred_at
            """,
            datetime.now(UTC) - timedelta(days=max(1, days)),
        )
        scopes = await connection.fetch(
            "SELECT conversation_id, tenant_id, channel_instance_id FROM conversations"
        )
        identities = await connection.fetch(
            "SELECT tenant_id, channel_instance_id, channel_user_id, display_name "
            "FROM channel_identities WHERE display_name IS NOT NULL AND display_name <> ''"
        )
    finally:
        await connection.close()
    scope_of = {
        str(item["conversation_id"]): (str(item["tenant_id"]), str(item["channel_instance_id"]))
        for item in scopes
    }
    name_of = {
        (
            str(item["tenant_id"]),
            str(item["channel_instance_id"]),
            str(item["channel_user_id"]),
        ): str(item["display_name"])
        for item in identities
    }
    loaded = []
    for row in rows:
        record = dict(row)
        tenant_id, instance_id = scope_of.get(str(record["conversation_id"]), ("", ""))
        if not tenant_id or not instance_id:
            continue
        record["tenant_id"] = tenant_id
        record["channel_instance_id"] = instance_id
        record["display_name"] = name_of.get(
            (tenant_id, instance_id, str(record["sender_channel_user_id"])), ""
        )
        loaded.append(record)
    return loaded


def mention_ids(content: Mapping[str, Any]) -> tuple[str, ...]:
    mentions = content.get("mentions")
    if not isinstance(mentions, list):
        return ()
    found: list[str] = []
    for item in mentions:
        if isinstance(item, dict) and isinstance(item.get("channel_user_id"), str):
            value = item["channel_user_id"]
            if value and value not in found:
                found.append(value)
    return tuple(found)


def _binding(
    row: Mapping[str, Any],
    aliases: Sequence[str],
    target: str,
    reason: str,
) -> dict[str, Any] | None:
    if not aliases or not target:
        return None
    return {
        "message_id": row["message_id"],
        "occurred_at": row["occurred_at"],
        "tenant_id": row["tenant_id"],
        "channel_instance_id": row["channel_instance_id"],
        "aliases": list(aliases),
        "channel_user_id": target,
        "reason": reason,
    }


def plan(rows: Sequence[Mapping[str, Any]], *, agent_id: str) -> list[dict[str, Any]]:
    from nexus.modules.conversation.application.content import text_of
    from nexus.modules.conversation.domain.alias import (
        equivalent_pairs,
        introduced_aliases,
        self_aliases,
    )

    bindings: list[dict[str, Any]] = []
    for row in rows:
        content = row["content"]
        if isinstance(content, str):
            content = json.loads(content)
        sender = str(row["sender_channel_user_id"] or "")
        if not sender or sender == agent_id:
            continue
        text = text_of(content) or ""
        if not text:
            continue

        self_binding = _binding(
            row,
            self_aliases(text, known_names=(str(row.get("display_name") or ""),)),
            sender,
            "self_intro",
        )
        if self_binding is not None:
            bindings.append(self_binding)
        introduced = introduced_aliases(text)
        if introduced:
            targets = [
                item
                for item in mention_ids(content)
                if item and item != agent_id and item != sender
            ]
            if len(targets) == 1:
                introduced_binding = _binding(row, introduced, targets[0], "introduced")
                if introduced_binding is not None:
                    bindings.append(introduced_binding)
        for left, right in equivalent_pairs(text):
            bindings.append(
                {
                    "message_id": row["message_id"],
                    "occurred_at": row["occurred_at"],
                    "tenant_id": row["tenant_id"],
                    "channel_instance_id": row["channel_instance_id"],
                    "aliases": [left, right],
                    "channel_user_id": "",
                    "reason": "equivalent",
                }
            )
    return bindings


async def apply(url: str, bindings: Sequence[dict[str, Any]]) -> int:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from nexus.modules.conversation.infrastructure.aliases import SqlPersonAliasRepository
    from nexus.modules.conversation.infrastructure.repositories import SqlMemoryLearningPolicyStore

    engine = create_async_engine(url)
    repository = SqlPersonAliasRepository(
        async_sessionmaker(engine, expire_on_commit=False),
        source_learning_gate=SqlMemoryLearningPolicyStore.source_allows_learning,
    )
    written = 0
    try:
        for binding in bindings:
            channel_user_id = binding["channel_user_id"]
            if not channel_user_id:
                # 等价对：两侧都能解析到人才绑（与运行时同一规则）
                ids: list[str] = []
                for alias in binding["aliases"]:
                    ids.extend(
                        await repository.resolve(
                            tenant_id=binding.get("tenant_id") or "",
                            channel_instance_id=binding.get("channel_instance_id") or "",
                            alias=alias,
                        )
                    )
                for target in dict.fromkeys(ids):
                    written += await repository.bind(
                        tenant_id=binding["tenant_id"],
                        channel_instance_id=binding["channel_instance_id"],
                        aliases=binding["aliases"],
                        channel_user_id=target,
                        source_message_id=binding["message_id"],
                        at=binding["occurred_at"],
                    )
                continue
            written += await repository.bind(
                tenant_id=binding["tenant_id"],
                channel_instance_id=binding["channel_instance_id"],
                aliases=binding["aliases"],
                channel_user_id=channel_user_id,
                source_message_id=binding["message_id"],
                at=binding["occurred_at"],
            )
    finally:
        await engine.dispose()
    return written


async def main_async(args: argparse.Namespace) -> int:
    url = database_url(args.database_url)
    rows = await load_rows(url, args.days)
    agent_id = os.environ.get("NEXUS_AGENT_CHANNEL_USER_ID", "")
    bindings = plan(rows, agent_id=agent_id)

    if args.out is not None:
        with args.out.open("w", encoding="utf-8", newline="\n") as sink:
            for binding in bindings:
                sink.write(json.dumps(binding, ensure_ascii=False, default=str) + "\n")

    if args.dry_run:
        print(f"dry_run messages={len(rows)} bindings={len(bindings)}")
        return 0

    written = await apply(url, bindings)
    print(f"messages={len(rows)} bindings={len(bindings)} new_aliases={written}")
    return 0


def main() -> int:
    args = parse_args()
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")
    load_env()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
