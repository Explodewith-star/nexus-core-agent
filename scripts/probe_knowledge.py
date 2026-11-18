"""授知链路（D1/D2/D4）真机验收探针。

**只读**：不写库、不调模型、不碰微信。跑完把输出贴回来就能判断这一轮有没有生效。

     uv run python scripts/probe_knowledge.py
     uv run python scripts/probe_knowledge.py --hours 6

三个区块分别对应三件要验的事：

1. **她学到了什么** —— `agent_knowledge` 的最近若干行。看 `kind` / `sensitivity` /
   `lock_state` / `consent` / `version` / `valid_to`。`valid_to IS NULL` 才是当前生效的那条。
2. **这一轮她为什么说话/不说话** —— `chat_actions.reason_code` 聚合。用来区分
   "她没学会"（第一条为空）和"她学会了但被闸门拦了"（reason_code 异常）。
3. **她还在不在解释自己的记忆机制** —— 扫这一轮的回复原文，命中黑名单的逐条列出。
   这是 D4 的零容忍指标（改前 8/97 条）。

中文输出走文件或直接看终端都可能乱码（Windows 控制台编码），所以这里把
**判定结论放在 ASCII 标签里**（`OK` / `FAIL` / `-`），中文只作为附带说明。
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from nexus.shared.infra.config import get_settings  # noqa: E402

#: 与 `reply.py::_MECHANISM_KEYWORD` 同源的判定（这里独立写一份，
#: 因为探针要能在"规则被改坏"时仍然发现异常，不能复用被测代码）。
_MECHANISM = re.compile(
    r"(?:我|自己)[^，,。！？!?…\n]{0,6}"
    r"(?:上下文|存档|记忆库|记忆里|时间戳|数据库|这一轮|本轮|系统里|检索|索引|永久保存|长期记忆)"
)


async def _knowledge(session_factory: async_sessionmaker, limit: int) -> None:
    print("\n== [1] agent_knowledge（她学到的东西）==")
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        """
                    SELECT topic, kind, sensitivity, lock_state, consent, version,
                           taught_by, length(body) AS body_len,
                           (valid_to IS NULL) AS active, recorded_at
                    FROM agent_knowledge
                    ORDER BY recorded_at DESC
                    LIMIT :limit
                    """
                    ),
                    {"limit": limit},
                )
            )
            .mappings()
            .all()
        )
    if not rows:
        print("  (empty) -> FAIL: 一条都没写进去，授知链路没生效（先看是不是没重启）")
        return
    for row in rows:
        flag = "active" if row["active"] else "superseded"
        print(
            f"  {flag:<10} v{row['version']} {row['kind']:<10} "
            f"sens={row['sensitivity']:<9} lock={row['lock_state']:<8} "
            f"consent={row['consent']:<8} len={row['body_len']:<5} "
            f"topic={row['topic']}"
        )
    active = [row for row in rows if row["active"]]
    print(f"  -> active={len(active)} / shown={len(rows)}")


async def _decisions(session_factory: async_sessionmaker, hours: int) -> None:
    print(f"\n== [2] chat_actions 最近 {hours} 小时（为什么说 / 为什么不说）==")
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        """
                    SELECT kind, reason_code, count(*) AS n
                    FROM chat_actions
                    WHERE occurred_at > now() - make_interval(hours => :hours)
                    GROUP BY kind, reason_code
                    ORDER BY n DESC
                    """
                    ),
                    {"hours": hours},
                )
            )
            .mappings()
            .all()
        )
    if not rows:
        print("  (empty) -> 这段时间没有决策记录，可能平台没在跑或没收到消息")
        return
    for row in rows:
        print(f"  {row['kind']:<12} {row['reason_code']!s:<28} {row['n']}")


async def _meta_narration(session_factory: async_sessionmaker, hours: int) -> None:
    print(f"\n== [3] 回复里的「记忆机制元叙述」最近 {hours} 小时（D4 零容忍）==")
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        """
                    SELECT created_at, aggregate_id, payload
                    FROM outbox
                    WHERE event_type = 'response.ready'
                      AND created_at > now() - make_interval(hours => :hours)
                    ORDER BY created_at DESC
                    LIMIT 200
                    """
                    ),
                    {"hours": hours},
                )
            )
            .mappings()
            .all()
        )
    bad: list[str] = []
    for row in rows:
        payload = row["payload"] or {}
        for part in payload.get("content_parts") or ():
            chunk = part.get("text") if isinstance(part, dict) else None
            if isinstance(chunk, str) and _MECHANISM.search(chunk):
                bad.append(chunk.strip())
    if not rows:
        print("  (no response.ready rows) -> 跳过：这段时间没有回复产出")
        return
    print(f"  扫描 {len(rows)} 条回复，命中 {len(bad)} 条")
    for chunk in bad[:10]:
        print(f"  HIT {chunk[:80]}")
    print("  -> " + ("OK" if not bad else "FAIL: 还有元叙述，出站整形没生效"))


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=int, default=3)
    parser.add_argument("--limit", type=int, default=12)
    args = parser.parse_args()

    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await _knowledge(factory, args.limit)
        await _decisions(factory, args.hours)
        await _meta_narration(factory, args.hours)
    finally:
        await engine.dispose()

    print("\n判定口径：")
    print("  [1] active 里既有你要的 quote，又有 sens=private/secret 且 lock=locked 的行 -> OK")
    print("  [2] reason_code 不应出现 generation_failed / task_lease_lost / budget_exhausted")
    print("  [3] 命中必须为 0")


asyncio.run(main())
