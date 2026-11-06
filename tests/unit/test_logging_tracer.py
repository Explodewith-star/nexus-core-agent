from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from structlog.testing import capture_logs

from nexus.shared.infra.tracing import LoggingTracer


class Clock:
    def now(self) -> datetime:
        return datetime(2026, 11, 3, 10, tzinfo=UTC)


async def test_nested_spans_inherit_ids_and_restore_context() -> None:
    tracer = LoggingTracer(Clock())
    with capture_logs() as logs:
        with tracer.span("turn", {"message_id": "m1"}):
            root = tracer.trace_id
            with tracer.span("generate"):
                assert tracer.trace_id == root
            assert tracer.trace_id == root
        assert tracer.trace_id is None
    completed = [row for row in logs if row["event"] == "span.finished"]
    child, parent = completed
    assert child["parent_operation_id"] == parent["operation_id"]
    assert child["trace_id"] == parent["trace_id"]
    assert child["attributes"]["message_id"] == "m1"
    assert parent["duration_ms"] >= child["duration_ms"] >= 0
    assert parent["started_at"] == parent["finished_at"]
    assert parent["status"] == "ok"


async def test_concurrent_turns_do_not_share_message_context() -> None:
    tracer = LoggingTracer(Clock())
    barrier = asyncio.Barrier(2)

    async def turn(message_id: str) -> None:
        with tracer.span("turn", {"message_id": message_id}):
            await barrier.wait()
            with tracer.span("call"):
                await asyncio.sleep(0)

    with capture_logs() as logs:
        await asyncio.gather(turn("m1"), turn("m2"))
    completed = [
        row for row in logs if row["event"] == "span.finished" and row["span_name"] == "call"
    ]
    assert {row["attributes"]["message_id"] for row in completed} == {"m1", "m2"}
    assert len({row["trace_id"] for row in completed}) == 2
    assert tracer.trace_id is None


async def test_error_type_is_logged_without_error_text_or_traceback() -> None:
    tracer = LoggingTracer(Clock())
    original = RuntimeError("private message and credentials")
    with capture_logs() as logs, pytest.raises(RuntimeError) as raised, tracer.span("call"):
        raise original
    assert raised.value is original
    completed = logs[-1]
    assert completed["status"] == "error"
    assert completed["error_types"] == ["RuntimeError"]
    assert "private message" not in repr(logs)
    assert tracer.trace_id is None


async def test_cancelled_span_restores_context_and_records_incomplete_call() -> None:
    tracer = LoggingTracer(Clock())
    with capture_logs() as logs, pytest.raises(asyncio.CancelledError), tracer.span("call"):
        raise asyncio.CancelledError()
    assert logs[-1]["error_types"] == ["CancelledError"]
    assert logs[-1]["status"] == "error"
    assert tracer.trace_id is None
