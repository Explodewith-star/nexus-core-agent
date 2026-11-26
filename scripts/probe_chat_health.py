"""回复链路健康度探针（第 0 步基线 + 第 1 步新鲜度观测）。

**只读**：不写库、不调模型、不碰微信。它回答 2026-11-20 事故里只能靠手工
join 四张表才能回答的问题：

1. **她决策时有多迟**（消息发出 → 写下决策）；
2. **回的是不是几分钟前的旧消息**（陈旧比例）；
3. **同一张表情有没有被连发**（是不是闸门没生效）；
4. **【L1 观测】如果现在就上新鲜度预算，会判掉多少条**——按 `directed` /
   `ambient` 分开，并且把"生成完还要多久才能真的发出去"（打字时长）算进去。

第 4 项是**纯离线推算**，不引入任何运行时改动：她要花多久打字由通道的
`TYPING_SPEED_CPS` 决定（默认 4 字/秒），所以
`预计送达时消息已经多旧 = 响应写出时刻 − 消息时刻 + 切换/节奏开销 + 字数/打字速度`。
把它和候选预算比一下，就能看出"预算该定多少"以及"光靠预算够不够"。

用法::

    uv run python scripts/probe_chat_health.py
    uv run python scripts/probe_chat_health.py --hours 24 --tenant t1
    uv run python scripts/probe_chat_health.py --hours 72 --typing-cps 4.0 --overhead-seconds 10
    uv run python scripts/probe_chat_health.py --out reports/chat-health.json

Windows 控制台是 GBK，中文输出会乱码，所以这里**默认只打 ASCII 摘要**；
想看完整中文/全量字段用 ``--out`` 写 UTF-8 文件。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from redis.asyncio import Redis  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker  # noqa: E402

from nexus.bootstrap.observability import ObservabilityService  # noqa: E402
from nexus.modules.conversation.domain.participation import (  # noqa: E402
    FAST_REJECT_REASONS,
)
from nexus.shared.infra.config import get_settings  # noqa: E402
from nexus.shared.infra.db import create_engine, create_session_factory  # noqa: E402

#: 判定线（与修复计划 §0 的验收指标同源）。只用于打印 OK/WARN，不参与任何决策。
LAG_P95_OK = 60.0
LAG_MAX_OK = 90.0
STALE_RATIO_OK = 0.05

#: 候选预算（秒）。**只是候选**——真正的值要由这份分布决定，不是拍脑袋。
AMBIENT_BUDGETS = (60, 90, 120, 180)
DIRECTED_BUDGETS = (120, 180, 300, 600)

#: ``ParticipationReason.is_directed`` 的闭集（会话内被直接叫到的那几种）。
_DIRECTED_REASONS = (
    "direct_message",
    "direct_mention",
    "reply_to_agent",
    "direct_question",
    "continuation",
)


def _verdict(value: float, limit: float) -> str:
    return "OK" if value <= limit else "WARN"


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


async def _freshness(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant: str,
    hours: int,
    typing_cps: float,
    overhead_seconds: float,
) -> dict[str, object]:
    """每条已发出的回复：消息多旧了才被写出，以及**预计送达时**有多旧。

    只取 ``action = reply``：``no_reply`` 没有正文、也就没有打字时长，
    但它同样有"决策多迟"，那一项由 :meth:`reply_health` 负责。
    """
    since = datetime.now(UTC) - timedelta(hours=max(1, hours))
    async with session_factory() as session:
        rows = (
            await session.execute(
                text("""
                WITH replies AS (
                    SELECT o.created_at AS responded_at,
                           m.occurred_at AS message_at,
                           c.kind,
                           (
                               SELECT a.reason_code
                               FROM chat_actions a
                               WHERE a.target_message_id = m.message_id
                                 AND a.conversation_id = m.conversation_id
                               ORDER BY a.occurred_at
                               LIMIT 1
                           ) AS reason_code,
                           COALESCE(
                               (
                                   SELECT sum(length(part ->> 'text'))
                                   FROM jsonb_array_elements(
                                       CASE
                                           WHEN jsonb_typeof(o.payload -> 'content_parts') = 'array'
                                           THEN o.payload -> 'content_parts'
                                           ELSE '[]'::jsonb
                                       END
                                   ) AS part
                                   WHERE part ->> 'type' = 'text'
                               ),
                               0
                           ) AS chars
                    FROM outbox o
                    JOIN conversations c
                      ON c.conversation_id = o.aggregate_id
                     AND c.tenant_id = :t
                    JOIN messages m
                      ON m.message_id = o.payload -> 'reply_to' ->> 'message_id'
                     AND m.conversation_id = o.aggregate_id
                    WHERE o.event_type = 'response.ready'
                      AND o.payload ->> 'action' = 'reply'
                      AND o.created_at >= :since
                )
                SELECT responded_at, message_at, kind, reason_code, chars
                FROM replies
                ORDER BY responded_at
                """),
                {"t": tenant, "since": since},
            )
        ).all()

    buckets: dict[str, list[dict[str, float]]] = {"directed": [], "ambient": []}
    for row in rows:
        directed = row.kind == "direct" or (row.reason_code or "") in _DIRECTED_REASONS
        generation_age = (row.responded_at - row.message_at).total_seconds()
        typing_seconds = (float(row.chars) / typing_cps) if typing_cps > 0 else 0.0
        send_age = generation_age + overhead_seconds + typing_seconds
        buckets["directed" if directed else "ambient"].append(
            {"generation_age": generation_age, "send_age": send_age}
        )

    def _summary(items: list[dict[str, float]], budgets: tuple[int, ...]) -> dict[str, object]:
        gen = [item["generation_age"] for item in items]
        send = [item["send_age"] for item in items]
        total = len(items) or 1
        return {
            "replies": len(items),
            "generation_age_seconds": {
                "p50": _percentile(gen, 0.50),
                "p90": _percentile(gen, 0.90),
                "max": max(gen) if gen else 0.0,
            },
            "send_age_seconds": {
                "p50": _percentile(send, 0.50),
                "p90": _percentile(send, 0.90),
                "max": max(send) if send else 0.0,
            },
            "would_be_stale_share": {
                str(budget): sum(1 for value in send if value > budget) / total
                for budget in budgets
            },
        }

    return {
        "window_hours": max(1, hours),
        "typing_cps": typing_cps,
        "overhead_seconds": overhead_seconds,
        "directed": _summary(buckets["directed"], DIRECTED_BUDGETS),
        "ambient": _summary(buckets["ambient"], AMBIENT_BUDGETS),
    }


def _print_freshness(freshness: dict[str, object]) -> None:
    print(
        "\n== freshness (observation only) typing_cps={cps} overhead={ovh}s ==".format(
            cps=freshness["typing_cps"], ovh=freshness["overhead_seconds"]
        )
    )
    for label in ("directed", "ambient"):
        item = cast(dict[str, Any], freshness[label])
        gen = cast(dict[str, float], item["generation_age_seconds"])
        send = cast(dict[str, float], item["send_age_seconds"])
        shares = cast(dict[str, float], item["would_be_stale_share"])
        print(
            "  {label:<8} n={n:<4} written p50={g50:6.1f}s p90={g90:6.1f}s | "
            "send_age p50={s50:6.1f}s p90={s90:6.1f}s max={smx:7.1f}s".format(
                label=label,
                n=item["replies"],
                g50=gen["p50"],
                g90=gen["p90"],
                s50=send["p50"],
                s90=send["p90"],
                smx=send["max"],
            )
        )
        pairs = " ".join(f"{budget}s={share:.0%}" for budget, share in shares.items())
        print(f"           would_be_stale: {pairs}")


async def _fast_path(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant: str,
    hours: int,
) -> dict[str, object]:
    """量化"把不说话的决策从拟人延迟里拿出来"能省多少。

    **完全离线**：只读 ``chat_actions``。判据是 ``FAST_REJECT_REASONS``——与运行时
    ``ParticipationPolicy.early_reject`` 共用同一份闭集，所以这个数字不是估计，
    而是"这些决策在实现 fast path 之后根本不需要排队等延迟"。

    "lane 秒数"用**同一会话内相邻两次决策的间隔中位数**×条数估算：那正是每条
    消息实际占用单会话串行通道的时长（2026-11-20 事故窗口实测 11.3 秒）。
    """
    since = datetime.now(UTC) - timedelta(hours=max(1, hours))
    async with session_factory() as session:
        rows = (
            await session.execute(
                text("""
                SELECT reason_code, count(*) AS decisions
                FROM chat_actions
                WHERE tenant_id = :t AND occurred_at >= :since
                GROUP BY reason_code
                """),
                {"t": tenant, "since": since},
            )
        ).all()
        gaps = (
            await session.execute(
                text("""
                WITH decided AS (
                    SELECT conversation_id, occurred_at,
                           lag(occurred_at) OVER (
                               PARTITION BY conversation_id ORDER BY occurred_at
                           ) AS previous_at
                    FROM chat_actions
                    WHERE tenant_id = :t AND occurred_at >= :since
                )
                SELECT EXTRACT(EPOCH FROM occurred_at - previous_at) AS gap_seconds
                FROM decided
                WHERE previous_at IS NOT NULL
                """),
                {"t": tenant, "since": since},
            )
        ).all()

    fast_reasons = {reason.value for reason in FAST_REJECT_REASONS}
    total = sum(int(row.decisions) for row in rows)
    fast = sum(int(row.decisions) for row in rows if row.reason_code in fast_reasons)
    values = [float(row.gap_seconds) for row in gaps if row.gap_seconds is not None]
    lane_seconds = _percentile(values, 0.5)
    return {
        "window_hours": max(1, hours),
        "decisions": total,
        "fast_rejectable": fast,
        "fast_share": (fast / total) if total else 0.0,
        "lane_seconds_p50": lane_seconds,
        "estimated_lane_seconds_recoverable": fast * lane_seconds,
        "by_reason": {
            row.reason_code: int(row.decisions) for row in rows if row.reason_code in fast_reasons
        },
    }


def _print_fast_path(fast: dict[str, object]) -> None:
    by_reason = cast(dict[str, int], fast["by_reason"])
    print("\n== fast path (observation only) ==")
    print(
        "  decisions={d} fast_rejectable={f} share={s:.1%} lane_p50={lane:.1f}s "
        "-> recoverable ~{rec:.0f}s".format(
            d=int(cast(int, fast["decisions"])),
            f=int(cast(int, fast["fast_rejectable"])),
            s=float(cast(float, fast["fast_share"])),
            lane=float(cast(float, fast["lane_seconds_p50"])),
            rec=float(cast(float, fast["estimated_lane_seconds_recoverable"])),
        )
    )
    for reason, count in sorted(by_reason.items(), key=lambda item: -item[1]):
        print(f"  {count:>5}  {reason}")


async def main() -> int:
    parser = argparse.ArgumentParser(description="回复链路健康度（只读）")
    parser.add_argument("--tenant", default="t1")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument(
        "--typing-cps",
        type=float,
        default=4.0,
        help="通道的打字速度（字/秒），与 NEXUS_CHANNEL 的 TYPING_SPEED_CPS 同源",
    )
    parser.add_argument(
        "--overhead-seconds",
        type=float,
        default=10.0,
        help="发送前固定开销的估计：切会话 + 节奏抖动 + 通道排队",
    )
    parser.add_argument("--out", default="", help="把完整 JSON 写到这个文件（UTF-8）")
    args = parser.parse_args()

    settings = get_settings()
    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        service = ObservabilityService(
            session_factory=session_factory,
            redis=redis,
            sticker_channel_instance_id=settings.channel_instance_id,
        )
        health = await service.reply_health(tenant_id=args.tenant, hours=args.hours)
        freshness = await _freshness(
            session_factory,
            tenant=args.tenant,
            hours=args.hours,
            typing_cps=args.typing_cps,
            overhead_seconds=args.overhead_seconds,
        )
        fast = await _fast_path(session_factory, tenant=args.tenant, hours=args.hours)
    finally:
        await redis.aclose()
        await engine.dispose()

    lag = health["decision_lag_seconds"]
    decisions = health["decisions"]
    sticker = health["sticker"]

    print(f"window={health['window_hours']}h tenant={health['tenant_id']}")
    print(
        "decision_lag p50={p50:.1f}s p95={p95:.1f}s p99={p99:.1f}s max={mx:.1f}s [{v}]".format(
            p50=lag["p50"],
            p95=lag["p95"],
            p99=lag["p99"],
            mx=lag["max"],
            v=_verdict(lag["p95"], LAG_P95_OK),
        )
    )
    print(
        "stale(decisions over {thr}s)={stale}/{total} ratio={ratio:.1%} [{v}]".format(
            thr=health["stale_threshold_seconds"],
            stale=decisions["stale"],
            total=decisions["total"],
            ratio=decisions["stale_ratio"],
            v=_verdict(decisions["stale_ratio"], STALE_RATIO_OK),
        )
    )
    sticker_ok = (
        sticker["source"] == "wechat_confirmed"
        and sticker["over_same_per_hour"] == 0
        and sticker["under_min_gap"] == 0
    )
    print(
        "sticker source={source} uses={uses} "
        "over_same_per_hour={over} under_min_gap={gap} [{v}]".format(
            source=sticker["source"],
            uses=sticker["uses"],
            over=sticker["over_same_per_hour"],
            gap=sticker["under_min_gap"],
            v="OK" if sticker_ok else "WARN",
        )
    )

    print("\nby reason_code:")
    for item in health["by_reason_code"]:
        print(f"  {item['decisions']:>5}  {item['reason_code']}")

    if health["slowest_conversations"]:
        print("\nslowest conversations (p95):")
        for item in health["slowest_conversations"]:
            print(
                f"  {item['p95_seconds']:>8.1f}s  {item['kind']:<7} "
                f"n={item['decisions']:<4} {item['conversation_id']}"
            )

    _print_freshness(freshness)
    _print_fast_path(fast)

    if args.out:
        target = Path(args.out)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {**health, "freshness": freshness, "fast_path": fast}
        await asyncio.to_thread(
            target.write_text,
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"\nwrote {target}")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
