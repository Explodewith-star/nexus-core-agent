"""L3 会话级合并的影子评估（只读）。

它做的事：把一段时间里的**真实消息**按新规则（``domain.turn_plan.plan_turn``）
重新走一遍，回答"如果当时就用水平触发 + 合并，会变成什么样"。

三个必须看的数：

1. ``turns`` —— 她会开口几次（对比当时真实发出了几条）；
2. ``superseded_directed`` —— 被作废的消息里有几条是 @ 她/引用她的，**必须是 0**；
3. ``target_age`` —— 每次开口时"这条消息已经多旧"（对比事故窗口的 4~9 分钟）。

**这是模拟，不是重放**：真实系统里消息到达与 worker 空闲是交错的，这里用
"服务时间 = 生成 + 打字估计"的离散推进近似；因此绝对值只能看量级，
关键是"方向对没对"和那条 0。

用法::

    uv run python scripts/probe_reconcile_shadow.py --conversation 57171225270@chatroom \
        --start 2026-11-20T09:10 --end 2026-11-20T10:10
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from nexus.modules.conversation.domain.turn_plan import (  # noqa: E402
    TurnCandidate,
    TurnPlanReason,
    plan_turn,
)
from nexus.shared.infra.config import get_settings  # noqa: E402

BEIJING = ZoneInfo("Asia/Shanghai")


def _text_of(content: object) -> str:
    data: object = content
    if isinstance(content, str):
        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            data = content
    if not isinstance(data, dict):
        return ""
    parts = data.get("parts") or []
    return " ".join(
        str(part.get("text") or "")
        for part in parts
        if isinstance(part, dict) and part.get("type") == "text"
    ).strip()


def _mentions(content: object, agent_id: str) -> bool:
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except json.JSONDecodeError:
            return False
    if not isinstance(content, dict):
        return False
    mentions = content.get("mentions") or []
    if any(isinstance(m, dict) and m.get("channel_user_id") == agent_id for m in mentions):
        return True
    return any(
        isinstance(part, dict)
        and part.get("type") == "quote"
        and part.get("quoted_sender_id") == agent_id
        for part in content.get("parts") or []
    )


async def main() -> int:
    parser = argparse.ArgumentParser(description="会话级合并的影子评估（只读）")
    parser.add_argument("--conversation", required=True)
    parser.add_argument("--start", required=True, help="本地时间，如 2026-11-20T09:10")
    parser.add_argument("--end", required=True)
    parser.add_argument("--agent", default="", help="默认取 NEXUS_AGENT_CHANNEL_USER_ID")
    parser.add_argument(
        "--service-seconds",
        type=float,
        default=20.0,
        help="一次开口占用多久（生成 + 打字估计）",
    )
    args = parser.parse_args()

    settings = get_settings()
    agent_id = args.agent or settings.agent_channel_user_id
    if not agent_id:
        print("缺少 agent id：传 --agent 或在 .env 配 NEXUS_AGENT_CHANNEL_USER_ID")
        return 2
    start = datetime.fromisoformat(args.start).replace(tzinfo=BEIJING).astimezone(UTC)
    end = datetime.fromisoformat(args.end).replace(tzinfo=BEIJING).astimezone(UTC)

    engine = create_async_engine(settings.database_url)
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text("""
                SELECT m.message_id, m.occurred_at, m.sender_channel_user_id, m.content,
                       m.channel_sequence,
                       EXISTS (
                           SELECT 1 FROM chat_actions a
                           WHERE a.target_message_id = m.message_id
                             AND a.conversation_id = m.conversation_id
                       ) AS decided
                FROM messages m
                WHERE m.conversation_id = :c AND m.occurred_at >= :s AND m.occurred_at < :e
                ORDER BY m.occurred_at, COALESCE(m.channel_sequence, -1), m.message_id
                """),
                {"c": args.conversation, "s": start, "e": end},
            )
        ).all()
        actual = (
            await conn.execute(
                text("""
                SELECT count(*) AS replies FROM outbox
                WHERE aggregate_id = :c AND event_type = 'response.ready'
                  AND payload ->> 'action' = 'reply'
                  AND created_at >= :s AND created_at < :e
                """),
                {"c": args.conversation, "s": start, "e": end},
            )
        ).scalar()
    await engine.dispose()

    candidates: list[TurnCandidate] = []
    for row in rows:
        if row.sender_channel_user_id == agent_id:
            continue
        candidates.append(
            TurnCandidate(
                message_id=row.message_id,
                sender_id=row.sender_channel_user_id,
                occurred_at=row.occurred_at,
                directed=_mentions(row.content, agent_id),
                channel_sequence=row.channel_sequence,
            )
        )

    pending = list(candidates)
    turns: list[tuple[datetime, str, float]] = []
    superseded: list[TurnCandidate] = []
    service = timedelta(seconds=max(0.0, args.service_seconds))
    cursor = pending[0].occurred_at if pending else start
    while pending:
        arrived = [item for item in pending if item.occurred_at <= cursor]
        if not arrived:
            cursor = pending[0].occurred_at
            continue
        plan = plan_turn(tuple(arrived), at=cursor)
        finished = set(plan.include_ids) | set(plan.supersede_ids)
        superseded.extend(item for item in arrived if item.message_id in plan.supersede_ids)
        pending = [item for item in pending if item.message_id not in finished]
        if plan.target_message_id is not None:
            target = next(
                (item for item in arrived if item.message_id == plan.target_message_id), None
            )
            if target is None:
                cursor = cursor + service
                continue
            turns.append(
                (cursor, plan.target_message_id, (cursor - target.occurred_at).total_seconds())
            )
            cursor = max(cursor + service, target.occurred_at + service)
        if plan.reason is TurnPlanReason.ALL_STALE:
            cursor = max(cursor, arrived[-1].occurred_at)

    directed = [item for item in candidates if item.directed]
    superseded_directed = [item for item in superseded if item.directed]
    ages = sorted(age for _, _, age in turns)
    p50 = ages[len(ages) // 2] if ages else 0.0
    p90 = ages[int(len(ages) * 0.9)] if ages else 0.0

    print(f"messages={len(candidates)} directed={len(directed)}")
    print(f"actual replies in window = {actual}")
    print(f"turn_slots              = {len(turns)}   （≠ 回复条数：参与判定仍会筛掉一部分）")
    print(f"superseded               = {len(superseded)}")
    verdict = "OK" if not superseded_directed else "FAIL"
    print(f"superseded_directed      = {len(superseded_directed)}  [{verdict}]")
    print(f"target_age p50={p50:.0f}s p90={p90:.0f}s max={(max(ages) if ages else 0):.0f}s")
    for at, message_id, age in turns[:40]:
        print(f"  {at.astimezone(BEIJING):%H:%M:%S} -> {message_id} (age {age:.0f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
