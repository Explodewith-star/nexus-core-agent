"""只读可观测接口（P6-R3 成本聚合 / P6-R6 trace 串联）。

**为什么放在组合根而不是某个模块的 interface**：这几条查询天然跨模块——
``chat_actions`` 属会话、``fact_records`` 属知识、``audit_log`` 属共享治理。
硬塞进任一模块都会让那个模块知道别人的表；而组合根本来就允许 import
infrastructure，是唯一能同时看见它们的地方。

**为什么不需要加 trace_id 列**：一条消息在系统里的每个环节都有稳定的联接键——
``inbound_events.message_id`` → ``messages.message_id`` →
``chat_actions.target_message_id`` → ``outbox.payload.reply_to.message_id``。
合并成员沿 ``merged_into:`` 找批尾；``aggregate_id`` 只用于校验会话，
不能仅凭同一会话就认为是这条消息的回复。
``message_id`` 在会话内唯一，join 起来就能还原端到端，比额外维护一列
更容易保证一致（不会出现"某一步忘了写 trace_id"）。``audit_log.trace_id``
留给将来接 OTel 时用。

两个接口都是只读的，不做任何写操作。
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, TypedDict

from fastapi import APIRouter, HTTPException, Query
from redis import RedisError
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.infrastructure.repositories import RedisStickerUsageQuery


class _ProviderPurposeStats(TypedDict):
    purpose: str
    logical_calls: int
    in_flight_calls: int
    failed_calls: int
    known_cost_calls: int
    unknown_cost_calls: int
    unknown_attempt_calls: int
    attempts: int
    cost_nano_usd: int


@dataclass(frozen=True)
class ObservabilityService:
    session_factory: async_sessionmaker[AsyncSession]
    monthly_budget_micro_usd: int = 0
    """0 表示不限制。单位是微美元，与 ``chat_actions.cost_micro_usd`` 一致。"""
    llm_call_ledger_enabled: bool = False
    redis: Redis | None = None
    sticker_channel_instance_id: str = "wx-1"

    async def stats(self, *, tenant_id: str, days: int) -> dict[str, Any]:
        since = datetime.now(UTC) - timedelta(days=max(1, days))
        async with self.session_factory() as session:
            by_reason = (
                await session.execute(
                    text(
                        "SELECT reason_code, count(*) AS decisions, "
                        "coalesce(sum(cost_micro_usd), 0) AS cost "
                        "FROM chat_actions WHERE tenant_id = :t AND occurred_at >= :since "
                        "GROUP BY reason_code ORDER BY decisions DESC"
                    ),
                    {"t": tenant_id, "since": since},
                )
            ).all()
            by_day = (
                await session.execute(
                    text(
                        "SELECT date_trunc('day', occurred_at)::date AS day, "
                        "coalesce(sum(cost_micro_usd), 0) AS cost, sum(decisions) AS decisions "
                        "FROM (SELECT occurred_at, cost_micro_usd, 1 AS decisions "
                        "FROM chat_actions WHERE tenant_id=:t UNION ALL "
                        "SELECT occurred_at, cost_micro_usd, 0 AS decisions "
                        "FROM episode_usage WHERE tenant_id=:t) costs WHERE occurred_at >= :since "
                        "GROUP BY day ORDER BY day"
                    ),
                    {"t": tenant_id, "since": since},
                )
            ).all()
            month_cost = int(
                (
                    await session.execute(
                        text(
                            "SELECT (SELECT coalesce(sum(cost_micro_usd), 0) FROM chat_actions "
                            "WHERE tenant_id=:t AND occurred_at >= date_trunc('month', now())) "
                            "+ (SELECT coalesce(sum(cost_micro_usd), 0) FROM episode_usage "
                            "WHERE tenant_id=:t AND occurred_at >= date_trunc('month', now()))"
                        ),
                        {"t": tenant_id},
                    )
                ).scalar_one()
            )
            memory = (
                await session.execute(
                    text(
                        "SELECT "
                        "(SELECT count(*) FROM fact_records WHERE tenant_id = :t "
                        " AND status = 'active') AS active_facts, "
                        "(SELECT count(*) FROM memory_candidates WHERE tenant_id = :t) "
                        " AS candidates, "
                        "(SELECT count(*) FROM forget_requests WHERE tenant_id = :t "
                        " AND status = 'completed') AS completed_forgets"
                    ),
                    {"t": tenant_id},
                )
            ).one()
            vectors = int(
                (
                    await session.execute(
                        text("SELECT count(*) FROM embeddings WHERE tenant_id = :t"),
                        {"t": tenant_id},
                    )
                ).scalar_one()
            )
            episode_usage = (
                await session.execute(
                    text(
                        "SELECT count(*), coalesce(sum(cost_micro_usd),0) FROM episode_usage "
                        "WHERE tenant_id=:t AND occurred_at >= :since"
                    ),
                    {"t": tenant_id, "since": since},
                )
            ).one()
            episode_count = int(
                await session.scalar(
                    text(
                        "SELECT count(*) FROM episode_records WHERE tenant_id=:t "
                        "AND expires_at > now()"
                    ),
                    {"t": tenant_id},
                )
                or 0
            )
            social = (
                await session.execute(
                    text(
                        "SELECT (SELECT count(*) FROM social_names WHERE tenant_id=:t) AS names, "
                        "(SELECT count(*) FROM social_relationships WHERE tenant_id=:t) AS people, "
                        "(SELECT count(*) FROM social_deliveries WHERE tenant_id=:t "
                        "AND status='pending') AS pending, "
                        "(SELECT count(*) FROM social_deliveries WHERE tenant_id=:t "
                        "AND status='delivered') AS delivered, "
                        "(SELECT count(*) FROM social_deliveries WHERE tenant_id=:t "
                        "AND status='expired') AS expired"
                    ),
                    {"t": tenant_id},
                )
            ).one()

        return {
            "tenant_id": tenant_id,
            "window_days": days,
            "window_cost_micro_usd": sum(int(row[2]) for row in by_reason) + int(episode_usage[1]),
            "provider_calls": await self.provider_call_stats(tenant_id=tenant_id, days=days),
            "episode_extraction": {
                "calls": int(episode_usage[0]),
                "cost_micro_usd": int(episode_usage[1]),
            },
            "by_reason_code": [
                {"reason_code": row[0], "decisions": int(row[1]), "cost_micro_usd": int(row[2])}
                for row in by_reason
            ],
            "by_day": [
                {"day": row[0].isoformat(), "cost_micro_usd": int(row[1]), "decisions": int(row[2])}
                for row in by_day
            ],
            "month": {
                "cost_micro_usd": month_cost,
                "budget_micro_usd": self.monthly_budget_micro_usd,
                "exceeded": bool(
                    self.monthly_budget_micro_usd and month_cost >= self.monthly_budget_micro_usd
                ),
                "ratio": (
                    round(month_cost / self.monthly_budget_micro_usd, 4)
                    if self.monthly_budget_micro_usd
                    else None
                ),
            },
            "memory": {
                "active_facts": int(memory[0]),
                "candidates": int(memory[1]),
                "completed_forgets": int(memory[2]),
                "indexed_vectors": vectors,
                "active_episodes": episode_count,
            },
            "social": {
                "name_events": int(social[0]),
                "people": int(social[1]),
                "pending_confirmations": int(social[2]),
                "confirmed_turns": int(social[3]),
                "expired_confirmations": int(social[4]),
            },
        }

    async def provider_call_stats(self, *, tenant_id: str, days: int) -> dict[str, Any]:
        """Report content-free provider usage separately from legacy decision totals."""
        if not self.llm_call_ledger_enabled:
            return {
                "enabled": False,
                "included_in_legacy_totals": False,
                "logical_calls": 0,
                "attempts": 0,
                "unknown_attempt_calls": 0,
                "known_cost_calls": 0,
                "unknown_cost_calls": 0,
                "in_flight_calls": 0,
                "failed_calls": 0,
                "cost_nano_usd": 0,
                "cost_micro_usd": 0,
                "by_purpose": [],
            }

        since = datetime.now(UTC) - timedelta(days=max(1, days))
        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT purpose, count(*) AS logical_calls, "
                        "count(*) FILTER (WHERE status='started') AS in_flight_calls, "
                        "count(*) FILTER (WHERE status='failed') AS failed_calls, "
                        "count(*) FILTER (WHERE cost_nano_usd IS NOT NULL) AS known_cost_calls, "
                        "count(*) FILTER (WHERE status<>'started' AND cost_nano_usd IS NULL) "
                        "AS unknown_cost_calls, "
                        "count(*) FILTER (WHERE status<>'started' AND attempt_count IS NULL) "
                        "AS unknown_attempt_calls, "
                        "coalesce(sum(attempt_count),0) AS attempts, "
                        "coalesce(sum(cost_nano_usd),0) AS cost_nano_usd "
                        "FROM llm_calls WHERE tenant_id=:tenant_id AND started_at>=:since "
                        "GROUP BY purpose ORDER BY purpose"
                    ),
                    {"tenant_id": tenant_id, "since": since},
                )
            ).all()

        purpose_rows: list[_ProviderPurposeStats] = [
            {
                "purpose": str(row[0]),
                "logical_calls": int(row[1]),
                "in_flight_calls": int(row[2]),
                "failed_calls": int(row[3]),
                "known_cost_calls": int(row[4]),
                "unknown_cost_calls": int(row[5]),
                "unknown_attempt_calls": int(row[6]),
                "attempts": int(row[7]),
                "cost_nano_usd": int(row[8]),
            }
            for row in rows
        ]
        totals = {
            "logical_calls": sum(row["logical_calls"] for row in purpose_rows),
            "in_flight_calls": sum(row["in_flight_calls"] for row in purpose_rows),
            "failed_calls": sum(row["failed_calls"] for row in purpose_rows),
            "known_cost_calls": sum(row["known_cost_calls"] for row in purpose_rows),
            "unknown_cost_calls": sum(row["unknown_cost_calls"] for row in purpose_rows),
            "unknown_attempt_calls": sum(row["unknown_attempt_calls"] for row in purpose_rows),
            "attempts": sum(row["attempts"] for row in purpose_rows),
            "cost_nano_usd": sum(row["cost_nano_usd"] for row in purpose_rows),
        }
        return {
            "enabled": True,
            "included_in_legacy_totals": False,
            **totals,
            "cost_micro_usd": (totals["cost_nano_usd"] + 500) // 1_000,
            "by_purpose": [
                {**row, "cost_micro_usd": (row["cost_nano_usd"] + 500) // 1_000}
                for row in purpose_rows
            ],
        }

    async def task_backlog(self, *, tenant_id: str) -> dict[str, Any]:
        async with self.session_factory() as session:
            rows = (
                await session.execute(
                    text("""
                    WITH pools(pool) AS (
                        VALUES ('chat'), ('enhancement')
                    ), counts AS (
                        SELECT pool,
                               count(*) FILTER (WHERE state = 'pending') AS pending,
                               count(*) FILTER (WHERE state = 'retry_wait') AS retry_wait,
                               count(*) FILTER (WHERE state = 'leased') AS leased,
                               count(*) FILTER (WHERE state = 'completed') AS completed,
                               count(*) FILTER (WHERE state = 'failed') AS failed,
                               count(*) FILTER (WHERE state = 'cancelled') AS cancelled,
                               count(*) FILTER (WHERE state = 'expired') AS expired,
                               GREATEST(
                                   0,
                                   COALESCE(
                                       max(EXTRACT(EPOCH FROM CURRENT_TIMESTAMP - occurred_at))
                                           FILTER (WHERE state IN ('pending', 'retry_wait')),
                                       0
                                   )
                               ) AS oldest_queued_age_seconds,
                               GREATEST(
                                   0,
                                   COALESCE(
                                       max(EXTRACT(EPOCH FROM CURRENT_TIMESTAMP - occurred_at))
                                           FILTER (
                                               WHERE state IN ('pending', 'retry_wait', 'leased')
                                           ),
                                       0
                                   )
                               ) AS oldest_active_age_seconds,
                               count(*) FILTER (
                                   WHERE pool = 'enhancement'
                                     AND task_kind IN (
                                         'observe_message', 'observe_turn', 'sync_observation'
                                     )
                                     AND state IN (
                                         'pending', 'retry_wait', 'leased', 'failed', 'expired'
                                     )
                               ) AS watermark_blocking,
                               GREATEST(
                                   0,
                                   COALESCE(
                                       max(EXTRACT(EPOCH FROM CURRENT_TIMESTAMP - occurred_at))
                                           FILTER (
                                               WHERE pool = 'enhancement'
                                                 AND task_kind IN (
                                                     'observe_message',
                                                     'observe_turn',
                                                     'sync_observation'
                                                 )
                                                 AND state IN (
                                                     'pending',
                                                     'retry_wait',
                                                     'leased',
                                                     'failed',
                                                     'expired'
                                                 )
                                           ),
                                       0
                                   )
                               ) AS oldest_watermark_age_seconds
                        FROM conversation_tasks
                        WHERE tenant_id = :tenant_id
                        GROUP BY pool
                    )
                    SELECT pools.pool,
                           COALESCE(counts.pending, 0) AS pending,
                           COALESCE(counts.retry_wait, 0) AS retry_wait,
                           COALESCE(counts.leased, 0) AS leased,
                           COALESCE(counts.completed, 0) AS completed,
                           COALESCE(counts.failed, 0) AS failed,
                           COALESCE(counts.cancelled, 0) AS cancelled,
                           COALESCE(counts.expired, 0) AS expired,
                           COALESCE(counts.oldest_queued_age_seconds, 0)
                               AS oldest_queued_age_seconds,
                           COALESCE(counts.oldest_active_age_seconds, 0)
                               AS oldest_active_age_seconds,
                           COALESCE(counts.watermark_blocking, 0) AS watermark_blocking,
                           COALESCE(counts.oldest_watermark_age_seconds, 0)
                               AS oldest_watermark_age_seconds
                    FROM pools
                    LEFT JOIN counts USING (pool)
                    ORDER BY pools.pool
                    """),
                    {"tenant_id": tenant_id},
                )
            ).all()

        pools: dict[str, dict[str, int | float]] = {}
        for row in rows:
            values = row._mapping
            pool = str(values["pool"])
            counts: dict[str, int | float] = {
                state: int(values[state])
                for state in (
                    "pending",
                    "retry_wait",
                    "leased",
                    "completed",
                    "failed",
                    "cancelled",
                    "expired",
                    "watermark_blocking",
                )
            }
            counts["active"] = counts["pending"] + counts["retry_wait"] + counts["leased"]
            counts["oldest_queued_age_seconds"] = float(values["oldest_queued_age_seconds"])
            counts["oldest_active_age_seconds"] = float(values["oldest_active_age_seconds"])
            counts["oldest_watermark_age_seconds"] = float(values["oldest_watermark_age_seconds"])
            pools[pool] = counts

        return {"tenant_id": tenant_id, "pools": pools}

    async def reply_health(
        self,
        *,
        tenant_id: str,
        hours: int = 24,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """回复链路健康度：**决策有多迟**、**回的是不是旧消息**、**表情有没有重复**。

        **只读，不参与任何决策。** 存在的理由是 2026-11-20 那场事故没有留下
        任何能直接回答这三个问题的数字：日志里只有一行行"已发送"，要判断
        "她是不是在补几分钟前的消息"必须手工 join 四张表。

        决策口径来自 ``chat_actions``；表情重复按通道确认记录计算。

        * **决策延迟** = ``chat_actions.occurred_at - messages.occurred_at``。
          用它而不是任务表的 ``finished_at``：后者含工期内无数次重试，
          且只覆盖走任务链路的路径。
        * **陈旧比例** = 延迟超过 ``stale_threshold_seconds`` 的决策占比。
          有人在 3 分钟后才得到回复，观感上和"没回"没差别。
        * **表情重复** = 同一会话内、同一 md5 在 1 小时内出现第 3 次，
          或与上一次间隔不足 5 分钟。这两条正是 ``sticker_policy.admits``
          的判据，所以它同时是"闸门有没有生效"的证据。

        排除 ``merged_into:`` 行：那些消息与批尾同时决策，计入会让分布偏斜。

        ``now`` 可注入（默认取系统时钟）：回放某一天的故障、以及集成测试里
        固定时刻造数，都需要"不读时钟"的入口。
        """
        since = (now or datetime.now(UTC)) - timedelta(hours=max(1, hours))
        stale_threshold = 120
        async with self.session_factory() as session:
            lag = (
                await session.execute(
                    text("""
                    WITH decided AS (
                        SELECT a.conversation_id,
                               EXTRACT(
                                   EPOCH FROM (a.occurred_at - m.occurred_at)
                               ) AS lag_seconds
                        FROM chat_actions a
                        JOIN messages m
                          ON m.message_id = a.target_message_id
                         AND m.conversation_id = a.conversation_id
                        WHERE a.tenant_id = :t
                          AND a.occurred_at >= :since
                          AND left(a.reason_code, 12) <> 'merged_into:'
                    )
                    SELECT count(*) AS decided,
                           COALESCE(
                               percentile_cont(0.5) WITHIN GROUP (ORDER BY lag_seconds), 0
                           ) AS p50,
                           COALESCE(
                               percentile_cont(0.95) WITHIN GROUP (ORDER BY lag_seconds), 0
                           ) AS p95,
                           COALESCE(
                               percentile_cont(0.99) WITHIN GROUP (ORDER BY lag_seconds), 0
                           ) AS p99,
                           COALESCE(max(lag_seconds), 0) AS max_lag,
                           count(*) FILTER (WHERE lag_seconds > :stale) AS stale
                    FROM decided
                    """),
                    {"t": tenant_id, "since": since, "stale": stale_threshold},
                )
            ).one()

            reasons = (
                await session.execute(
                    text(
                        "SELECT reason_code, count(*) AS decisions "
                        "FROM chat_actions "
                        "WHERE tenant_id = :t AND occurred_at >= :since "
                        "AND left(reason_code, 12) <> 'merged_into:' "
                        "GROUP BY reason_code ORDER BY decisions DESC"
                    ),
                    {"t": tenant_id, "since": since},
                )
            ).all()

            slowest = (
                await session.execute(
                    text("""
                    WITH decided AS (
                        SELECT a.conversation_id,
                               EXTRACT(
                                   EPOCH FROM (a.occurred_at - m.occurred_at)
                               ) AS lag_seconds
                        FROM chat_actions a
                        JOIN messages m
                          ON m.message_id = a.target_message_id
                         AND m.conversation_id = a.conversation_id
                        WHERE a.tenant_id = :t
                          AND a.occurred_at >= :since
                          AND left(a.reason_code, 12) <> 'merged_into:'
                    )
                    SELECT d.conversation_id, c.kind,
                           count(*) AS decisions,
                           COALESCE(
                               percentile_cont(0.95) WITHIN GROUP (ORDER BY d.lag_seconds), 0
                           ) AS p95_seconds
                    FROM decided d
                    JOIN conversations c ON c.conversation_id = d.conversation_id
                    GROUP BY d.conversation_id, c.kind
                    HAVING count(*) >= 5
                    ORDER BY p95_seconds DESC
                    LIMIT 5
                    """),
                    {"t": tenant_id, "since": since},
                )
            ).all()

        sticker = await self._sticker_health(tenant_id, since)
        decided = int(lag.decided)
        stale = int(lag.stale)
        return {
            "tenant_id": tenant_id,
            "window_hours": max(1, hours),
            "stale_threshold_seconds": stale_threshold,
            "decisions": {
                "total": decided,
                "stale": stale,
                "stale_ratio": (stale / decided) if decided else 0.0,
            },
            "decision_lag_seconds": {
                "p50": float(lag.p50),
                "p95": float(lag.p95),
                "p99": float(lag.p99),
                "max": float(lag.max_lag),
            },
            "by_reason_code": [
                {"reason_code": row.reason_code, "decisions": int(row.decisions)} for row in reasons
            ],
            "slowest_conversations": [
                {
                    "conversation_id": row.conversation_id,
                    "kind": row.kind,
                    "decisions": int(row.decisions),
                    "p95_seconds": float(row.p95_seconds),
                }
                for row in slowest
            ],
            "sticker": sticker,
        }

    async def _sticker_health(self, tenant_id: str, since: datetime) -> dict[str, int | str]:
        stats: dict[str, int | str] = {
            "uses": 0,
            "over_same_per_hour": 0,
            "under_min_gap": 0,
            "source": "unavailable",
        }
        if self.redis is None:
            return stats
        query = RedisStickerUsageQuery(
            self.redis, tenant_id=tenant_id, channel_instance_id=self.sticker_channel_instance_id
        )
        try:
            uses = await query.confirmed_uses(since)
        except RedisError:
            return stats
        windows: dict[tuple[str, str], deque[datetime]] = defaultdict(deque)
        over_hour = under_gap = 0
        for chat, use in uses:
            window = windows[(chat, use.md5)]
            while window and use.at - window[0] >= timedelta(hours=1):
                window.popleft()
            over_hour += int(len(window) >= 2)
            under_gap += int(bool(window and use.at - window[-1] < timedelta(minutes=5)))
            window.append(use.at)
        return {
            "uses": len(uses),
            "over_same_per_hour": over_hour,
            "under_min_gap": under_gap,
            "source": "wechat_confirmed",
        }

    async def trace(self, *, message_id: str) -> dict[str, Any]:
        """按消息 ID 还原端到端：事件 → 消息 → 决策 → 投递。

        任意一环缺失都如实返回 ``None``，不合成"看起来完整"的记录——
        trace 的价值全在"能看出是哪一步没发生"。
        """
        async with self.session_factory() as session:
            event = (
                await session.execute(
                    text(
                        "SELECT event_id, conversation_id, occurred_at, received_at "
                        "FROM inbound_events WHERE message_id = :m ORDER BY received_at LIMIT 1"
                    ),
                    {"m": message_id},
                )
            ).first()
            message = (
                await session.execute(
                    text(
                        "SELECT conversation_id, sender_channel_user_id, occurred_at, "
                        "channel_sequence FROM messages WHERE message_id = :m"
                    ),
                    {"m": message_id},
                )
            ).first()
            action = (
                await session.execute(
                    text(
                        "SELECT action_id, kind, reason_code, model_reason, cost_micro_usd, "
                        "occurred_at FROM chat_actions WHERE target_message_id = :m "
                        "ORDER BY action_id LIMIT 1"
                    ),
                    {"m": message_id},
                )
            ).first()
            response_target = message_id
            if (
                action is not None
                and action[1] == "merged"
                and action[2].startswith("merged_into:")
            ):
                response_target = action[2].removeprefix("merged_into:")
            outboxes = (
                await session.execute(
                    text(
                        "SELECT id, event_type, attempts, created_at, published_at, "
                        "payload->>'response_id' AS response_id "
                        "FROM outbox WHERE event_type = 'response.ready' "
                        "AND aggregate_type = 'conversation' AND aggregate_id = :c "
                        "AND payload->>'conversation_id' = :c "
                        "AND (payload->'reply_to'->>'message_id' = :m "
                        "OR (payload->'reply_to'->>'message_id' IS NULL "
                        "AND payload->>'message_id' = :m)) ORDER BY id LIMIT 2"
                    ),
                    {
                        "m": response_target,
                        "c": message[0] if message is not None else "",
                    },
                )
            ).all()
            outbox = outboxes[0] if len(outboxes) == 1 else None
            task = (
                await session.execute(
                    text(
                        "SELECT available_at, finished_at, state, attempt, last_error "
                        "FROM conversation_tasks WHERE pool = 'chat' AND task_kind = 'reply' "
                        "AND conversation_id = :c AND source_message_id = :m"
                    ),
                    {"c": message[0] if message is not None else "", "m": response_target},
                )
            ).one_or_none()
            model_calls = (
                await session.execute(
                    text(
                        "SELECT purpose, status, attempt_count, started_at, finished_at "
                        "FROM llm_calls WHERE conversation_id = :c AND message_id = :m "
                        "ORDER BY started_at, call_id LIMIT 50"
                    ),
                    {"c": message[0] if message is not None else "", "m": response_target},
                )
            ).all()
            episode_usage = (
                await session.execute(
                    text(
                        "SELECT count(*), coalesce(sum(cost_micro_usd),0) "
                        "FROM episode_usage WHERE message_id=:m"
                    ),
                    {"m": message_id},
                )
            ).one()
            episodes = (
                await session.execute(
                    text(
                        "SELECT e.episode_id, e.visibility, e.category FROM episode_sources s "
                        "JOIN episode_records e ON e.episode_id=s.episode_id WHERE s.message_id=:m"
                    ),
                    {"m": message_id},
                )
            ).all()
            social_names = (
                await session.execute(
                    text(
                        "SELECT source_message_id, accepted, private, conversation_id "
                        "FROM social_names WHERE source_message_id=:m"
                    ),
                    {"m": message_id},
                )
            ).all()
            social_delivery = (
                await session.execute(
                    text(
                        "SELECT response_id, status, delivered_at, received_ids "
                        "FROM social_deliveries WHERE source_message_id=:m"
                    ),
                    {"m": response_target},
                )
            ).all()

        if event is None and message is None:
            raise KeyError(message_id)

        return {
            "message_id": message_id,
            "response_target_message_id": response_target,
            "task": (
                None
                if task is None
                else {
                    "available_at": _iso(task[0]),
                    "finished_at": _iso(task[1]),
                    "state": task[2],
                    "attempt": int(task[3]),
                    "last_error": task[4],
                }
            ),
            "model_calls": [
                {
                    "purpose": row[0],
                    "status": row[1],
                    "attempt_count": row[2],
                    "started_at": _iso(row[3]),
                    "finished_at": _iso(row[4]),
                }
                for row in model_calls
            ],
            "outbox_link_status": (
                "matched" if len(outboxes) == 1 else "ambiguous" if outboxes else "missing"
            ),
            "social": {
                "name_events": [
                    {
                        "source_message_id": row[0],
                        "accepted": row[1],
                        "private": row[2],
                        "conversation_id": row[3],
                    }
                    for row in social_names
                ],
                "deliveries": [
                    {
                        "response_id": row[0],
                        "status": row[1],
                        "confirmed_at": _iso(row[2]),
                        "source_delivered_at": _iso(row[2]),
                        "confirmation_received_at": None,
                        "received_message_ids": row[3],
                    }
                    for row in social_delivery
                ],
            },
            "episode_memory": {
                "classification_calls": int(episode_usage[0]),
                "classification_cost_micro_usd": int(episode_usage[1]),
                "records": [
                    {"episode_id": row[0], "visibility": row[1], "category": row[2]}
                    for row in episodes
                ],
            },
            "event": (
                None
                if event is None
                else {
                    "event_id": event[0],
                    "received_at": _iso(event[3]),
                    "occurred_at": _iso(event[2]),
                }
            ),
            "message": (
                None
                if message is None
                else {
                    "conversation_id": message[0],
                    "sender_channel_user_id": message[1],
                    "occurred_at": _iso(message[2]),
                    "channel_sequence": message[3],
                }
            ),
            "decision": (
                None
                if action is None
                else {
                    "action_id": int(action[0]),
                    "kind": action[1],
                    "reason_code": action[2],
                    "model_reason": action[3],
                    "cost_micro_usd": None if action[4] is None else int(action[4]),
                    "occurred_at": _iso(action[5]),
                }
            ),
            "outbox": (
                None
                if outbox is None
                else {
                    "id": int(outbox[0]),
                    "event_type": outbox[1],
                    "response_id": outbox[5],
                    "attempts": int(outbox[2]),
                    "created_at": _iso(outbox[3]),
                    "published": outbox[4] is not None,
                    "published_at": _iso(outbox[4]),
                }
            ),
        }


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def build_router(service: ObservabilityService) -> APIRouter:
    router = APIRouter(tags=["observability"])

    @router.get("/stats")
    async def stats(
        tenant_id: str = Query(min_length=1),
        days: int = Query(default=7, ge=1, le=90),
    ) -> dict[str, Any]:
        return await service.stats(tenant_id=tenant_id, days=days)

    @router.get("/tasks/backlog")
    async def task_backlog(tenant_id: str = Query(min_length=1)) -> dict[str, Any]:
        return await service.task_backlog(tenant_id=tenant_id)

    @router.get("/replies/health")
    async def reply_health(
        tenant_id: str = Query(min_length=1),
        hours: int = Query(default=24, ge=1, le=168),
    ) -> dict[str, Any]:
        return await service.reply_health(tenant_id=tenant_id, hours=hours)

    @router.get("/trace/{message_id}")
    async def trace(message_id: str) -> dict[str, Any]:
        try:
            return await service.trace(message_id=message_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "trace_not_found", "message": "这条消息在库里不存在"},
            ) from exc

    return router


__all__ = ["ObservabilityService", "build_router"]
