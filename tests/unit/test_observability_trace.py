from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import TextClause

from nexus.bootstrap.observability import ObservabilityService

NOW = datetime(2026, 11, 3, 10, tzinfo=UTC)


class Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows

    def first(self) -> tuple[Any, ...] | None:
        return self.rows[0] if self.rows else None

    def all(self) -> list[tuple[Any, ...]]:
        return self.rows

    def one(self) -> tuple[Any, ...]:
        assert len(self.rows) == 1
        return self.rows[0]

    def one_or_none(self) -> tuple[Any, ...] | None:
        assert len(self.rows) <= 1
        return self.first()


class Session:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    async def __aenter__(self) -> Session:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, query: TextClause, params: dict[str, Any]) -> Rows:
        cursor = self.db.execute(str(query), params)
        names = [col[0] for col in cursor.description]
        rows = [
            tuple(
                datetime.fromisoformat(value)
                if value is not None and names[index].endswith("_at")
                else value
                for index, value in enumerate(row)
            )
            for row in cursor.fetchall()
        ]
        return Rows(rows)


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    with sqlite3.connect(":memory:") as connection:
        connection.executescript(
            """
            CREATE TABLE inbound_events (
                event_id TEXT, conversation_id TEXT, message_id TEXT,
                occurred_at TEXT, received_at TEXT);
            CREATE TABLE messages (
                message_id TEXT, conversation_id TEXT, sender_channel_user_id TEXT,
                occurred_at TEXT, channel_sequence INTEGER);
            CREATE TABLE chat_actions (
                action_id INTEGER, kind TEXT, reason_code TEXT, model_reason TEXT,
                cost_micro_usd INTEGER, occurred_at TEXT, target_message_id TEXT);
            CREATE TABLE outbox (
                id INTEGER, event_type TEXT, aggregate_type TEXT, aggregate_id TEXT,
                payload TEXT, attempts INTEGER, created_at TEXT, published_at TEXT);
            CREATE TABLE episode_usage (message_id TEXT, cost_micro_usd INTEGER);
            CREATE TABLE episode_sources (episode_id TEXT, message_id TEXT);
            CREATE TABLE episode_records (episode_id TEXT, visibility TEXT, category TEXT);
            CREATE TABLE social_names (
                source_message_id TEXT, accepted INTEGER, private INTEGER, conversation_id TEXT);
            CREATE TABLE social_deliveries (
                source_message_id TEXT, response_id TEXT, status TEXT,
                delivered_at TEXT, received_ids TEXT);
            CREATE TABLE conversation_tasks (
                source_message_id TEXT, conversation_id TEXT, task_kind TEXT, pool TEXT,
                available_at TEXT, finished_at TEXT, state TEXT, attempt INTEGER, last_error TEXT);
            CREATE TABLE llm_calls (
                tenant_id TEXT, purpose TEXT, status TEXT, started_at TEXT,
                attempt_count INTEGER, cost_nano_usd INTEGER, conversation_id TEXT,
                message_id TEXT, call_id TEXT, finished_at TEXT);
            """
        )
        for sequence in (1, 2):
            connection.execute(
                "INSERT INTO messages VALUES (?, 'c1', 'user', ?, ?)",
                (f"m{sequence}", NOW.isoformat(), sequence),
            )
        connection.execute(
            "INSERT INTO chat_actions VALUES (1, 'reply', 'direct_message', NULL, NULL, ?, 'm1')",
            (NOW.isoformat(),),
        )
        yield connection


def service(db: sqlite3.Connection) -> ObservabilityService:
    return ObservabilityService(
        session_factory=cast(async_sessionmaker[AsyncSession], lambda: Session(db))
    )


def add_outbox(
    db: sqlite3.Connection,
    row_id: int,
    *,
    message_id: str = "m1",
    conversation_id: str = "c1",
    legacy: bool = False,
    event_type: str = "response.ready",
) -> None:
    payload: dict[str, Any] = {
        "conversation_id": conversation_id,
        "response_id": f"response-{row_id}",
    }
    if legacy:
        payload["message_id"] = message_id
    else:
        payload["reply_to"] = {"message_id": message_id}
    db.execute(
        "INSERT INTO outbox VALUES (?, ?, 'conversation', ?, ?, 0, ?, NULL)",
        (row_id, event_type, conversation_id, json.dumps(payload), NOW.isoformat()),
    )


async def test_trace_uses_canonical_reply_target_not_latest_conversation(
    db: sqlite3.Connection,
) -> None:
    add_outbox(db, 1)
    add_outbox(db, 2, message_id="m2")

    result = await service(db).trace(message_id="m1")

    assert result["outbox"]["id"] == 1
    assert result["outbox"]["response_id"] == "response-1"
    assert result["outbox_link_status"] == "matched"


async def test_trace_does_not_invent_delivery_for_silent_message(db: sqlite3.Connection) -> None:
    add_outbox(db, 2, message_id="m2")
    result = await service(db).trace(message_id="m1")
    assert result["outbox"] is None
    assert result["outbox_link_status"] == "missing"


async def test_trace_does_not_pick_one_of_duplicate_exact_matches(db: sqlite3.Connection) -> None:
    add_outbox(db, 1)
    add_outbox(db, 2)
    result = await service(db).trace(message_id="m1")
    assert result["outbox"] is None
    assert result["outbox_link_status"] == "ambiguous"


@pytest.mark.parametrize(
    "conversation,event_type",
    [("other", "response.ready"), ("c1", "message.created")],
)
async def test_trace_rejects_wrong_conversation_or_event_type(
    db: sqlite3.Connection, conversation: str, event_type: str
) -> None:
    add_outbox(db, 1, conversation_id=conversation, event_type=event_type)
    assert (await service(db).trace(message_id="m1"))["outbox"] is None


async def test_trace_keeps_legacy_explicit_target_support(db: sqlite3.Connection) -> None:
    add_outbox(db, 1, legacy=True)
    assert (await service(db).trace(message_id="m1"))["outbox"]["id"] == 1


async def test_canonical_target_takes_precedence_over_conflicting_legacy_field(
    db: sqlite3.Connection,
) -> None:
    add_outbox(db, 1, message_id="m2")
    payload = json.dumps(
        {"conversation_id": "c1", "reply_to": {"message_id": "m2"}, "message_id": "m1"}
    )
    db.execute("UPDATE outbox SET payload=?", (payload,))
    assert (await service(db).trace(message_id="m1"))["outbox"] is None


async def test_trace_resolves_merged_member_to_batch_tail(db: sqlite3.Connection) -> None:
    db.execute(
        "UPDATE chat_actions SET kind='merged', reason_code='merged_into:m2' "
        "WHERE target_message_id='m1'"
    )
    add_outbox(db, 2, message_id="m2")
    result = await service(db).trace(message_id="m1")
    assert result["response_target_message_id"] == "m2"
    assert result["decision"]["kind"] == "merged"
    assert result["outbox"]["id"] == 2


async def test_overflow_is_not_claimed_as_covered_by_a_reply(db: sqlite3.Connection) -> None:
    db.execute("UPDATE chat_actions SET kind='merged', reason_code='merged_overflow'")
    add_outbox(db, 2, message_id="m2")
    assert (await service(db).trace(message_id="m1"))["outbox"] is None


async def test_unknown_cost_is_not_reported_as_free(db: sqlite3.Connection) -> None:
    result = await service(db).trace(message_id="m1")
    assert result["decision"]["cost_micro_usd"] is None


async def test_provider_costs_are_separate_and_keep_unknown_values_explicit(
    db: sqlite3.Connection,
) -> None:
    # **不能用固定的 NOW**：`provider_call_stats` 按 `days` 开窗，写死成某个日期
    # 之后用例会随真实时间流逝变成"一条都查不到"（2026-11-11 就踩到了）。
    recent = datetime.now(UTC).replace(microsecond=0).isoformat()
    db.executemany(
        "INSERT INTO llm_calls (tenant_id, purpose, status, started_at, attempt_count, "
        "cost_nano_usd) VALUES ('t1', ?, ?, ?, ?, ?)",
        [
            ("reply_generation", "succeeded", recent, 2, 12_500),
            ("embedding", "succeeded", recent, 2, None),
            ("rerank", "succeeded", recent, 3, None),
            ("memory_extraction", "failed", recent, None, None),
            ("reflection", "started", recent, None, None),
        ],
    )
    db.commit()
    observed = ObservabilityService(
        session_factory=cast(async_sessionmaker[AsyncSession], lambda: Session(db)),
        llm_call_ledger_enabled=True,
    )

    result = await observed.provider_call_stats(tenant_id="t1", days=7)

    assert result["logical_calls"] == 5
    assert result["attempts"] == 7
    assert result["unknown_attempt_calls"] == 1
    assert result["known_cost_calls"] == 1
    assert result["unknown_cost_calls"] == 3
    assert result["in_flight_calls"] == 1
    assert result["failed_calls"] == 1
    assert result["cost_nano_usd"] == 12_500
    assert result["cost_micro_usd"] == 13
    assert result["included_in_legacy_totals"] is False
    assert "prompt" not in repr(result) and "response" not in repr(result)


async def test_delivery_source_time_does_not_invent_confirmation_receive_time(
    db: sqlite3.Connection,
) -> None:
    db.execute(
        "INSERT INTO social_deliveries VALUES ('m1', 'r1', 'delivered', ?, '[]')",
        (NOW.isoformat(),),
    )
    result = await service(db).trace(message_id="m1")
    delivery = result["social"]["deliveries"][0]
    assert delivery["source_delivered_at"] == NOW.isoformat()
    assert delivery["confirmed_at"] == delivery["source_delivered_at"]
    assert delivery["confirmation_received_at"] is None


async def test_trace_reports_task_and_model_attempts_for_same_reply(db: sqlite3.Connection) -> None:
    at = NOW.isoformat()
    db.execute(
        "INSERT INTO conversation_tasks VALUES "
        "('m1', 'c1', 'reply', 'chat', ?, ?, 'completed', 1, NULL)",
        (at, at),
    )
    db.execute(
        "INSERT INTO llm_calls VALUES "
        "('t1', 'reply_generation', 'succeeded', ?, 2, NULL, 'c1', 'm1', 'call1', ?),"
        "('t1', 'reply_generation', 'started', ?, NULL, NULL, 'c1', 'm2', 'call2', NULL)",
        (at, at, at),
    )
    trace = await service(db).trace(message_id="m1")
    assert trace["task"]["state"] == "completed"
    assert trace["task"]["available_at"] == at
    assert len(trace["model_calls"]) == 1
    assert trace["model_calls"][0]["attempt_count"] == 2
    assert (await service(db).trace(message_id="m2"))["task"] is None


async def test_trace_unknown_message_raises(db: sqlite3.Connection) -> None:
    with pytest.raises(KeyError):
        await service(db).trace(message_id="missing")
