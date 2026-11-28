"""P4-R1 的 HTTP 端到端验收。

单元测试证明编排对、仓储集成测试证明持久化对，这里证明**接口层对**：
请求怎么映射、Result 怎么映射成响应码、前置动作（建会话）是否幂等、
未配置模型时会不会炸。

运行：

    uv run pytest -m integration tests/integration/test_replies_api.py
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.bootstrap.api import create_app
from nexus.bootstrap.container import build_container
from nexus.shared.application.llm import LlmCallError, LlmRequest, LlmResponse, LlmUsage
from nexus.shared.infra.config import get_settings

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
CONV = "api-conv"


class FixedClock:
    def now(self) -> datetime:
        return NOW


class StubLlm:
    def __init__(self, reply: str = "先看 df -h。") -> None:
        self.reply = reply
        self.calls = 0

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.calls += 1
        body = json.dumps({"should_send": True, "reply": self.reply, "reason": "direct"})
        return LlmResponse(
            text=body,
            model=request.model,
            usage=LlmUsage(input_tokens=100, output_tokens=10),
            latency_ms=8,
        )


class BrokenLlm:
    async def complete(self, request: LlmRequest) -> LlmResponse:
        raise LlmCallError("未配置", retryable=False)


def _auth_headers(container: object) -> dict[str, str]:
    """本地 `.env` 配了内部令牌时，`/internal/*` 一律要求 Bearer。

    不带的话失败信息只有 `assert 401 == 200`，与"鉴权"这件事毫无关联——
    2026-11-22 实测因此积了 14 条假红。
    """
    token = getattr(getattr(container, "settings", None), "internal_api_token", "") or ""
    return {"authorization": f"Bearer {token}"} if token else {}


@pytest.fixture
async def make_client():  # type: ignore[no-untyped-def]
    """按需构造 app；返回 (client, session_factory, llm)。"""
    # These endpoints count generation and claim checks. Empathy has its own model call.
    settings = get_settings().model_copy(update={"empathy_enabled": False})
    disposables: list[object] = []

    async def factory(llm: object | None = None):  # type: ignore[no-untyped-def]
        container = build_container(
            settings,
            clock=FixedClock(),
            llm=llm if llm is not None else StubLlm(),  # type: ignore[arg-type]
        )
        disposables.append(container.engine)
        async with container.session_factory() as s:
            await s.execute(
                text(
                    "TRUNCATE outbox, chat_actions, autonomy_budgets, messages, "
                    "inbound_events, conversations CASCADE"
                )
            )
            await s.commit()
        transport = httpx.ASGITransport(app=create_app(container))
        # ????????????`.env` ????? `/internal/*` ???? Bearer?
        # ?????? `assert 401 == 200`?????????????2026-11-22 ????
        client = httpx.AsyncClient(
            transport=transport, base_url="http://test", headers=_auth_headers(container)
        )
        disposables.append(client)
        return client, container.session_factory, container.llm

    yield factory

    for item in reversed(disposables):
        close = getattr(item, "aclose", None) or getattr(item, "dispose", None)
        if close is not None:
            await close()


def directed(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "conversation_id": CONV,
        "tenant_id": "t1",
        "message_id": "m-1",
        "sender_channel_user_id": "u1",
        "text": "磁盘满了怎么排查？",
        "signal": {"mentioned": True},
    }
    base.update(overrides)
    return base


def chatter(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "conversation_id": CONV,
        "tenant_id": "t1",
        "message_id": "m-9",
        "text": "今天中午吃啥",
        "signal": {"interest_score": 0.05},
    }
    base.update(overrides)
    return base


async def scalar(factory: async_sessionmaker[AsyncSession], sql: str, **params: object) -> object:
    async with factory() as s:
        return await s.scalar(text(sql), params)


# ------------------------------------------------------------------ 正向路径


async def test_directed_message_returns_sendable_reply(make_client) -> None:  # type: ignore[no-untyped-def]
    client, factory, llm = await make_client()

    response = await client.post("/internal/replies", json=directed())

    assert response.status_code == 200
    body = response.json()
    assert body["sendable"] is True
    assert body["action"] == "reply"
    assert body["reply_text"] == "先看 df -h。"
    assert body["decision"]["reason"] == "direct_mention"
    assert body["model_calls"] == 1
    assert body["audit_reason_code"] == "direct_mention"
    assert body["budget_initialised"] is True
    assert body["blocked_reasons"] == []
    assert body["response"]["schema_version"] == "1.0"
    assert body["response"]["content_parts"][0]["text"] == body["reply_text"]
    # 两次模型调用：生成 1 次 + 陈述核验 1 次（P4-R3 开启后默认如此）。
    # audit.model_calls 仍是一条记录，但用量是两次之和——记账宁可粗，不能少。
    assert llm.calls == 2

    # 副作用：outbox 一条、chat_actions 一条
    assert await scalar(factory, "SELECT count(*) FROM outbox") == 1
    assert await scalar(factory, "SELECT count(*) FROM chat_actions") == 1


async def test_conversation_is_auto_created_and_left_intact(make_client) -> None:  # type: ignore[no-untyped-def]
    client, factory, _ = await make_client()

    await client.post("/internal/replies", json=chatter())
    await client.post("/internal/replies", json=chatter(message_id="m-10"))

    rows = await scalar(
        factory, "SELECT count(*) FROM conversations WHERE conversation_id=:c", c=CONV
    )
    assert rows == 1, "幂等：第二次调用不能重复建会话"


async def test_budget_is_not_created_when_nothing_was_sent(make_client) -> None:  # type: ignore[no-untyped-def]
    client, factory, _ = await make_client()

    await client.post("/internal/replies", json=chatter())

    assert await scalar(factory, "SELECT count(*) FROM autonomy_budgets") == 0
    assert await scalar(factory, "SELECT count(*) FROM outbox") == 0


# ------------------------------------------------------------- 沉默与拦截路径


async def test_chatter_returns_no_reply_without_calling_model(make_client) -> None:  # type: ignore[no-untyped-def]
    client, _, llm = await make_client()

    body = (await client.post("/internal/replies", json=chatter())).json()

    assert body["sendable"] is False
    assert body["action"] == "no_reply"
    assert body["decision"]["reason"] == "no_signal"
    assert body["model_calls"] == 0
    assert llm.calls == 0


async def test_unsupported_claim_reports_blocked_reasons(make_client) -> None:  # type: ignore[no-untyped-def]
    client, factory, _ = await make_client()

    body = (
        await client.post(
            "/internal/replies",
            json=directed(
                claims=[
                    {
                        "claim_id": "c1",
                        "text": "磁盘两小时前就满了",
                        "verification": "unsupported",
                    }
                ]
            ),
        )
    ).json()

    assert body["sendable"] is False
    assert body["model_calls"] == 1, "模型确实被调用过"
    assert "unsupported_claims" in body["blocked_reasons"]
    assert body["audit_reason_code"].startswith("output_policy_blocked:")

    # 门禁拦下 → 没写 outbox、没扣预算，但审计要留痕
    assert await scalar(factory, "SELECT count(*) FROM outbox") == 0
    assert await scalar(factory, "SELECT count(*) FROM autonomy_budgets") == 0
    assert await scalar(factory, "SELECT count(*) FROM chat_actions") == 1


async def test_sensitivity_escalation_is_blocked(make_client) -> None:  # type: ignore[no-untyped-def]
    client, _, _ = await make_client()

    body = (
        await client.post(
            "/internal/replies",
            json=directed(disclosure_scope="tenant_public", sensitivity="secret"),
        )
    ).json()

    assert body["sendable"] is False
    assert body["blocked_reasons"]


# ------------------------------------------------------------------ 失败路径


async def test_missing_llm_returns_503_not_crash(make_client) -> None:  # type: ignore[no-untyped-def]
    client, factory, _ = await make_client(BrokenLlm())

    response = await client.post("/internal/replies", json=directed())

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "llm_unavailable"
    # 失败必须整体回滚
    assert await scalar(factory, "SELECT count(*) FROM outbox") == 0
    assert await scalar(factory, "SELECT count(*) FROM autonomy_budgets") == 0


async def test_invalid_body_returns_422(make_client) -> None:  # type: ignore[no-untyped-def]
    client, _, _ = await make_client()

    response = await client.post("/internal/replies", json={"conversation_id": CONV})

    assert response.status_code == 422


async def test_unknown_enum_value_returns_422(make_client) -> None:  # type: ignore[no-untyped-def]
    client, _, _ = await make_client()

    response = await client.post(
        "/internal/replies", json=directed(disclosure_scope="whole_universe")
    )

    assert response.status_code == 422


async def test_health_reports_llm_readiness(make_client) -> None:  # type: ignore[no-untyped-def]
    client, _, _ = await make_client()

    body = (await client.get("/health")).json()

    assert body["status"] == "ok"
    assert body["llm_ready"] is True
    assert body["business_timezone"] == "Asia/Shanghai"
    assert body["message_merge"] == {
        "quiet_seconds": 6.0,
        "max_wait_seconds": 20.0,
        "max_messages": 5,
    }
