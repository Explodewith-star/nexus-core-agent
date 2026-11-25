"""重建/校验「按人聚合」的熟人册投影（person_summaries）。

投影的价值全在**可重建**：名单不对只是数据问题，不是"她不认识人"。
所以这个脚本要能在两种模式下跑：

* ``--check``：只对比，不写。列出事件表与投影的差异（漂移）。
* ``--rebuild``：按事件表重算全部人，写回投影。

判据（与 ``SqlPersonSummaryRepository.refresh`` 同一口径）：
``first_seen_at`` / ``last_seen_at`` / ``message_count`` 必须等于事件表里
同一人的 ``min`` / ``max`` / ``sum``，``first_conversation_id`` 取最早那行。

用法：

```powershell
uv run python scripts/rebuild_person_summaries.py --check
uv run python scripts/rebuild_person_summaries.py --rebuild
```
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import text

from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

#: 一次对比的直接给出的行数上限。漂移通常只有几行；上千行说明该直接 rebuild。
_DISPLAY_LIMIT = 30


@dataclass(frozen=True, kw_only=True)
class Drift:
    kind: str
    tenant_id: str
    channel_instance_id: str
    channel_user_id: str
    detail: str


_AGGREGATE_SQL = """
WITH expected AS (
    SELECT
        tenant_id,
        channel_instance_id,
        subject_channel_user_id AS channel_user_id,
        min(first_seen_at) AS first_seen_at,
        max(last_seen_at) AS last_seen_at,
        sum(message_count) AS message_count
    FROM person_encounters
    GROUP BY tenant_id, channel_instance_id, subject_channel_user_id
)
SELECT
    coalesce(e.tenant_id, s.tenant_id) AS tenant_id,
    coalesce(e.channel_instance_id, s.channel_instance_id) AS channel_instance_id,
    coalesce(e.channel_user_id, s.subject_channel_user_id) AS channel_user_id,
    e.first_seen_at AS expected_first,
    s.first_seen_at AS actual_first,
    e.last_seen_at AS expected_last,
    s.last_seen_at AS actual_last,
    e.message_count AS expected_count,
    s.message_count AS actual_count
FROM expected e
FULL OUTER JOIN person_summaries s
    ON s.tenant_id = e.tenant_id
   AND s.channel_instance_id = e.channel_instance_id
   AND s.subject_channel_user_id = e.channel_user_id
WHERE e.channel_user_id IS NULL
   OR s.subject_channel_user_id IS NULL
   OR e.first_seen_at <> s.first_seen_at
   OR e.last_seen_at <> s.last_seen_at
   OR e.message_count <> s.message_count
ORDER BY 1, 2, 3
"""


async def check(factory: object) -> int:
    async with factory() as session:  # type: ignore[operator]
        rows = (await session.execute(text(_AGGREGATE_SQL))).all()
        total = (await session.execute(text("SELECT count(*) FROM person_summaries"))).scalar_one()
        people = (
            await session.execute(
                text("SELECT count(DISTINCT subject_channel_user_id) FROM person_encounters")
            )
        ).scalar_one()

    print(f"投影行数={total}  事件表里的人={people}  漂移={len(rows)}")
    if not rows:
        print("一致：投影与事件表聚合相同。")
        return 0
    for row in rows[:_DISPLAY_LIMIT]:
        if row.actual_first is None:
            kind = "缺行"
        elif row.expected_first is None:
            kind = "孤儿行"
        else:
            kind = "字段不符"
        detail = (
            f"first {row.expected_first}→{row.actual_first}"
            f" last {row.expected_last}→{row.actual_last}"
            f" count {row.expected_count}→{row.actual_count}"
        )
        print(f"  [{kind}] {row.channel_user_id}: {detail}")
    if len(rows) > _DISPLAY_LIMIT:
        print(f"  …… 还有 {len(rows) - _DISPLAY_LIMIT} 行，直接跑 --rebuild")
    return 1


async def rebuild(factory: object) -> int:
    """按事件表重算投影：先清空再整体插入（投影无外部引用，整体重算最省事）。"""
    now = datetime.now(UTC)
    async with factory() as session, session.begin():  # type: ignore[operator]
        await session.execute(text("DELETE FROM person_summaries"))
        result = await session.execute(
            text(
                """
                INSERT INTO person_summaries (
                    tenant_id, channel_instance_id, subject_channel_user_id,
                    first_conversation_id, first_seen_at, last_seen_at, message_count,
                    first_message_id, first_quote, intro_kind, rebuilt_at
                )
                SELECT DISTINCT ON (tenant_id, channel_instance_id, subject_channel_user_id)
                    tenant_id, channel_instance_id, subject_channel_user_id,
                    conversation_id, first_seen_at, last_seen_at, message_count,
                    first_message_id, first_quote, intro_kind, :now
                FROM (
                    SELECT
                        tenant_id, channel_instance_id, subject_channel_user_id,
                        conversation_id, first_seen_at, first_message_id, first_quote, intro_kind,
                        max(last_seen_at) OVER person AS last_seen_at,
                        sum(message_count) OVER person AS message_count
                    FROM person_encounters
                    WINDOW person AS (
                        PARTITION BY tenant_id, channel_instance_id, subject_channel_user_id
                    )
                ) AS aggregated
                ORDER BY tenant_id, channel_instance_id, subject_channel_user_id,
                         first_seen_at ASC
                """
            ),
            {"now": now},
        )
    print(f"已重建 {result.rowcount} 行投影（rebuilt_at={now.isoformat()}）。")
    return 0


async def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="熟人册投影：校验或重建")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="只对比，不写库")
    group.add_argument("--rebuild", action="store_true", help="按事件表重算全部人")
    args = parser.parse_args(argv)
    if not args.check and not args.rebuild:
        parser.print_help()
        return 2

    engine = create_engine(get_settings().database_url)
    factory = create_session_factory(engine)
    try:
        return await (rebuild(factory) if args.rebuild else check(factory))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
