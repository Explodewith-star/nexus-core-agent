"""只读可观测接口（P6-R3 成本聚合 / P6-R6 trace 串联）。

**为什么放在组合根而不是某个模块的 interface**：这几条查询天然跨模块——
``chat_actions`` 属会话、``fact_records`` 属知识、``audit_log`` 属共享治理。
硬塞进任一模块都会让那个模块知道别人的表；而组合根本来就允许 import
infrastructure，是唯一能同时看见它们的地方。

**为什么不需要加 trace_id 列**：一条消息在系统里的每个环节都有稳定的联接键——
``inbound_events.message_id`` → ``messages.message_id`` →
``chat_actions.target_message_id`` → ``outbox.aggregate_id``/payload。
``message_id`` 在会话内唯一，join 起来就能还原端到端，比额外维护一列
更容易保证一致（不会出现"某一步忘了写 trace_id"）。``audit_log.trace_id``
留给将来接 OTel 时用。

两个接口都是只读的，不做任何写操作。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@dataclass(frozen=True)
class ObservabilityService:
    session_factory: async_sessionmaker[AsyncSession]
    monthly_budget_micro_usd: int = 0
    """0 表示不限制。单位是微美元，与 ``chat_actions.cost_micro_usd`` 一致。"""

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
            outbox = (
                await session.execute(
                    text(
                        "SELECT id, event_type, attempts, created_at, published_at "
                        "FROM outbox WHERE payload->>'message_id' = :m "
                        "OR payload->>'conversation_id' = :c ORDER BY id DESC LIMIT 1"
                    ),
                    {
                        "m": message_id,
                        "c": message[0] if message is not None else "",
                    },
                )
            ).first()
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
                    {"m": message_id},
                )
            ).all()

        if event is None and message is None:
            raise KeyError(message_id)

        return {
            "message_id": message_id,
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
                    "cost_micro_usd": int(action[4] or 0),
                    "occurred_at": _iso(action[5]),
                }
            ),
            "outbox": (
                None
                if outbox is None
                else {
                    "id": int(outbox[0]),
                    "event_type": outbox[1],
                    "attempts": int(outbox[2]),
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
