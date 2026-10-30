"""P4-R9 端到端：真实 LLM 调用 → 生成 → 门禁 → 序列化。

**只有这个文件会真的花钱**，因此标记为 ``live`` 并且**不进 ``gate.py``**：

```powershell
# 手工验收（需要 .env 里的 NEXUS_DEEPSEEK_API_KEY，单次约 1~2 分钱）
uv run pytest -m live tests/integration/test_live_llm.py -v
```

为什么单独一支而不是把 StubLlm 换成真的：
* 真实调用受网络、限流、模型版本波动影响，进自动闸门会让 CI 变红得毫无信息量；
* 但完全不测真实调用，等于从未验证过 Prompt 组装、JSON 协议解析、
  截断逻辑在真模型上是否成立——P4 的整个链路都在假设这些是对的。

这里断言的是**契约层面的不变量**，不是具体文案：
回复非空、长度受限、不泄露原始 JSON、闲聊不烧钱。
不猜模型会说什么，那种测试维护成本高于价值。
"""

from __future__ import annotations

import json
import os

import httpx
import pytest
from sqlalchemy import text

from nexus.bootstrap.api import create_app
from nexus.bootstrap.container import build_container
from nexus.shared.infra.config import get_settings

pytestmark = [pytest.mark.integration, pytest.mark.live]

CONV = "live-conv"
NEEDS_KEY = pytest.mark.skipif(
    not os.environ.get("NEXUS_DEEPSEEK_API_KEY")
    and not (get_settings().deepseek_api_key or "").strip(),
    reason="需要 NEXUS_DEEPSEEK_API_KEY（live 测试会产生费用）",
)


@pytest.fixture
async def client():  # type: ignore[no-untyped-def]
    settings = get_settings()
    container = build_container(settings)
    async with container.session_factory() as s:
        await s.execute(
            text(
                "TRUNCATE outbox, chat_actions, autonomy_budgets, messages, "
                "inbound_events, conversations CASCADE"
            )
        )
        await s.commit()

    transport = httpx.ASGITransport(app=create_app(container, enable_relay=False))
    async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=120.0) as c:
        yield c, container.session_factory
    await container.aclose()


def directed(text: str, *, message_id: str = "live-1") -> dict[str, object]:
    return {
        "conversation_id": CONV,
        "tenant_id": "t1",
        "channel_type": "wechat_desktop",
        "channel_instance_id": "wx-1",
        "message_id": message_id,
        "text": text,
        "signal": {"mentioned": True},
    }


@NEEDS_KEY
async def test_live_llm_produces_sendable_reply(client) -> None:  # type: ignore[no-untyped-def]
    """真实模型能产出可发送的回复，且结构符合契约。"""
    http, _ = client

    response = await http.post("/internal/replies", json=directed("服务器磁盘满了，先看什么？"))
    assert response.status_code == 200
    body = response.json()

    print("\n--- live 回复 ---")
    print(body.get("reply_text"))
    print("--- 耗时/用量见 response.audit.model_calls ---")
    print(json.dumps(body["response"]["audit"]["model_calls"], ensure_ascii=False))

    assert body["sendable"] is True, f"未发送，审计原因：{body['audit_reason_code']}"
    assert body["decision"]["reason"] == "direct_mention"

    text_out = body["reply_text"]
    assert text_out, "模型返回了空回复"
    assert len(text_out) <= 200, "超过 max_chars 未被截断"
    # 不能把协议外壳漏给用户
    assert "should_send" not in text_out
    assert not text_out.strip().startswith("{")


@NEEDS_KEY
async def test_live_llm_uses_message_body(client) -> None:  # type: ignore[no-untyped-def]
    """回归：曾把 message_id 当正文喂给模型。

    用两个语义完全不同的问题，确认模型确实读到了正文而不是一串 ID
    （此前所有消息都回"没有具体问题可回答"）。这里不断言文案，
    只断言两次都成功产出可发送回复。
    """
    http, _ = client

    first = await http.post(
        "/internal/replies", json=directed("Python 里怎么判断列表为空？", message_id="live-a")
    )
    second = await http.post(
        "/internal/replies", json=directed("MySQL 死锁怎么排查？", message_id="live-b")
    )

    assert first.json()["sendable"] is True
    assert second.json()["sendable"] is True
    assert first.json()["reply_text"] != second.json()["reply_text"], (
        "两个不同问题不该得到同一句回复"
    )


async def test_live_never_calls_model_for_group_chatter(client) -> None:  # type: ignore[no-untyped-def]
    """不指向 Agent 的闲聊必须一次模型都不调——这条不需要 Key 也能验（省钱逻辑）。"""
    http, _ = client

    response = await http.post(
        "/internal/replies",
        json={
            "conversation_id": CONV,
            "tenant_id": "t1",
            "message_id": "live-chatter",
            "text": "今天中午吃啥",
            "signal": {"interest_score": 0.05},
        },
    )
    body = response.json()

    assert body["sendable"] is False
    assert body["model_calls"] == 0
    assert body["audit_reason_code"] == "no_signal"
