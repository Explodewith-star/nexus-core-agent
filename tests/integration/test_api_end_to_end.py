"""接口层端到端测试（P1-R3）。

从 HTTP 请求进入，穿透 interface → application → domain → infrastructure，
验证真实文件库中的落库结果与错误映射。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.bootstrap.api import create_app
from nexus.bootstrap.container import Container
from nexus.modules.conversation.application.receive_event import ReceiveEventHandler
from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures"
NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)


class FixedClock:
    def now(self) -> datetime:
        return NOW


@pytest.fixture
async def client():  # type: ignore[no-untyped-def]
    """构造一个指向真实数据库、但使用独立 session 的 app。"""
    settings = get_settings()
    engine = create_engine(settings.database_url)
    factory = create_session_factory(engine)

    async with factory() as s:
        await s.execute(text("TRUNCATE outbox, messages, inbound_events, conversations CASCADE"))
        await s.commit()

    handler = ReceiveEventHandler(
        uow_factory=lambda: SqlAlchemyUnitOfWork(factory),
        clock=FixedClock(),
    )
    container = Container(
        settings=settings,
        engine=engine,
        session_factory=factory,
        redis=__import__("redis.asyncio", fromlist=["Redis"]).Redis.from_url(settings.redis_url),
        clock=FixedClock(),
        receive_event_handler=handler,
    )
    app = create_app(container)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c, factory

    await engine.dispose()


def load(name: str) -> dict[str, object]:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


async def row_counts(factory: async_sessionmaker[AsyncSession]) -> tuple[int, int, int]:
    async with factory() as s:
        inbound = await s.scalar(text("SELECT count(*) FROM inbound_events")) or 0
        messages = await s.scalar(text("SELECT count(*) FROM messages")) or 0
        outbox_rows = await s.scalar(text("SELECT count(*) FROM outbox")) or 0
    return int(inbound), int(messages), int(outbox_rows)


async def test_post_event_persists_and_returns_200(client) -> None:  # type: ignore[no-untyped-def]
    http, factory = client

    response = await http.post("/internal/events", json=load("f1-group-mention.json"))

    assert response.status_code == 200
    body = response.json()
    assert body["duplicate"] is False
    assert body["outcome"] == "accepted"
    assert body["conversation_id"] == "c-group-1"

    inbound, messages, outbox_rows = await row_counts(factory)
    assert (inbound, messages, outbox_rows) == (1, 1, 1)


async def test_duplicate_post_returns_duplicate_true(client) -> None:  # type: ignore[no-untyped-def]
    http, factory = client
    payload = load("f1-group-mention.json")

    first = await http.post("/internal/events", json=payload)
    second = await http.post("/internal/events", json=payload)

    assert first.status_code == 200 and first.json()["duplicate"] is False
    assert second.status_code == 200 and second.json()["duplicate"] is True
    assert await row_counts(factory) == (1, 1, 1)


async def test_invalid_payload_returns_422(client) -> None:  # type: ignore[no-untyped-def]
    http, factory = client
    payload = load("f1-group-mention.json")
    del payload["idempotency_key"]

    response = await http.post("/internal/events", json=payload)

    assert response.status_code == 422
    assert await row_counts(factory) == (0, 0, 0)


async def test_scope_mismatch_returns_409(client) -> None:  # type: ignore[no-untyped-def]
    http, factory = client
    await http.post("/internal/events", json=load("f1-group-mention.json"))
    before = await row_counts(factory)

    conflicting = load("f1-group-mention.json")
    conflicting["event_id"] = "evt-conflict-01"
    conflicting["idempotency_key"] = "wx-1:c-group-1:999999"
    conflicting["channel"]["channel_instance_id"] = "wx-2"  # type: ignore[index]

    response = await http.post("/internal/events", json=conflicting)

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "scope_mismatch"
    assert await row_counts(factory) == before


async def test_out_of_order_event_returns_outcome(client) -> None:  # type: ignore[no-untyped-def]
    http, factory = client
    await http.post("/internal/events", json=load("f1-group-mention.json"))

    payload = load("f1-group-mention.json")
    payload["event_id"] = "evt-out-of-order-1"
    payload["idempotency_key"] = "wx-1:c-group-1:777777"
    payload["message"]["message_id"] = "m-late"  # type: ignore[index]
    payload["message"]["channel_sequence"] = 10  # type: ignore[index]

    response = await http.post("/internal/events", json=payload)

    assert response.status_code == 200
    assert response.json()["outcome"] == "out_of_order"

    async with factory() as s:
        seq = await s.scalar(
            text("SELECT last_sequence FROM conversations WHERE conversation_id='c-group-1'")
        )
    assert seq == 1001  # 未被乱序事件推进


async def test_all_fixtures_via_http(client) -> None:  # type: ignore[no-untyped-def]
    http, factory = client

    for path in sorted(FIXTURE_DIR.glob("*.json")):
        response = await http.post("/internal/events", json=json.loads(path.read_text("utf-8")))
        assert response.status_code == 200, (path.name, response.text)

    inbound, messages, _ = await row_counts(factory)
    assert inbound == 5
    assert messages == 4  # f5 是撤回事件，不产生消息行


async def test_health_endpoint(client) -> None:  # type: ignore[no-untyped-def]
    http, _ = client

    response = await http.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_openapi_schema_is_available(client) -> None:  # type: ignore[no-untyped-def]
    http, _ = client

    response = await http.get("/openapi.json")

    assert response.status_code == 200
    schema = response.json()
    assert "/internal/events" in schema["paths"]
