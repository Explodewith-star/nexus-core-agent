from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import replace
from typing import Any

import httpx
import pytest

from nexus.shared.application.llm import (
    LlmCallError,
    LlmImage,
    LlmMessage,
    LlmRequest,
    LlmRole,
)
from nexus.shared.infra.llm_deepseek import DeepSeekProvider
from nexus.shared.infra.tracing import InMemoryTracer

REQUEST = LlmRequest(
    model="deepseek-flash",
    messages=(
        LlmMessage(role=LlmRole.SYSTEM, content="你是助手"),
        LlmMessage(role=LlmRole.USER, content="在吗"),
    ),
    temperature=0.3,
    max_output_tokens=128,
    json_mode=True,
)

OK_BODY: dict[str, Any] = {
    "model": "deepseek-flash",
    "choices": [
        {
            "message": {"role": "assistant", "content": "在的，什么事"},
            "finish_reason": "stop",
        }
    ],
    "usage": {
        "prompt_tokens": 1000,
        "prompt_cache_hit_tokens": 800,
        "prompt_cache_miss_tokens": 200,
        "completion_tokens": 20,
    },
}


def provider_with(
    handler: Any, **kwargs: Any
) -> tuple[DeepSeekProvider, list[float], list[httpx.Request]]:
    calls: list[httpx.Request] = []
    sleeps: list[float] = []

    def recording(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request, len(calls))  # type: ignore[no-any-return]

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    client = httpx.AsyncClient(transport=httpx.MockTransport(recording))
    provider = DeepSeekProvider("sk-test", client=client, sleep=fake_sleep, **kwargs)
    return provider, sleeps, calls


def respond(request: httpx.Request, _call: int) -> httpx.Response:
    return httpx.Response(200, json=OK_BODY)


async def test_successful_call_parses_text_and_usage() -> None:
    provider, _, _ = provider_with(respond)

    response = await provider.complete(REQUEST)

    assert response.text == "在的，什么事"
    assert response.model == "deepseek-flash"
    assert response.finish_reason == "stop"
    assert response.usage.input_tokens == 1000
    assert response.usage.cached_tokens == 800
    assert response.usage.output_tokens == 20
    assert response.usage.cache_hit_ratio == pytest.approx(0.8)


async def test_request_payload_is_openai_compatible() -> None:
    provider, _, calls = provider_with(respond)

    await provider.complete(REQUEST)

    request = calls[0]
    assert request.url.path.endswith("/chat/completions")
    assert request.headers["authorization"] == "Bearer sk-test"
    body = json.loads(request.content)
    assert body["model"] == "deepseek-flash"
    assert body["temperature"] == 0.3
    assert body["max_tokens"] == 128
    assert body["response_format"] == {"type": "json_object"}
    assert body["stream"] is False
    assert body["messages"][0] == {"role": "system", "content": "你是助手"}


async def test_image_payload_uses_user_data_blocks_and_preserves_system_prefix() -> None:
    provider, _, calls = provider_with(respond)
    image = LlmImage(
        source_message_id="m1",
        media_ref="image:test",
        mime_type="image/png",
        data=b"test-image",
    )
    await provider.complete(
        replace(
            REQUEST,
            messages=(
                REQUEST.messages[0],
                replace(REQUEST.messages[1], images=(image,)),
            ),
        )
    )
    messages = json.loads(calls[0].content)["messages"]
    assert messages[0] == {"role": "system", "content": "你是助手"}
    assert messages[1]["content"][1]["text"].endswith("msg:m1")
    url = messages[1]["content"][2]["image_url"]
    assert base64.b64decode(url["url"].split(",", 1)[1]) == image.data
    assert url["detail"] == "high"
    assert "test-image" not in repr(image)


@pytest.mark.parametrize(
    "role,model",
    [
        (LlmRole.SYSTEM, "deepseek-flash"),
        (LlmRole.ASSISTANT, "deepseek-flash"),
        (LlmRole.USER, "deepseek-chat"),
    ],
)
async def test_images_are_rejected_for_non_user_or_unapproved_models(
    role: LlmRole,
    model: str,
) -> None:
    provider, _, calls = provider_with(respond)
    image = LlmImage(
        source_message_id="m1",
        media_ref="image:test",
        mime_type="image/jpeg",
        data=b"test-image",
    )
    with pytest.raises(LlmCallError):
        await provider.complete(
            replace(
                REQUEST,
                model=model,
                messages=(LlmMessage(role=role, content="test", images=(image,)),),
            )
        )
    assert not calls


async def test_retries_on_429_then_succeeds() -> None:
    def handler(request: httpx.Request, call: int) -> httpx.Response:
        if call == 1:
            return httpx.Response(429, json={"error": "rate limited"})
        return httpx.Response(200, json=OK_BODY)

    tracer = InMemoryTracer()
    provider, sleeps, calls = provider_with(handler, max_retries=2, tracer=tracer)

    response = await provider.complete(REQUEST)

    assert response.text == "在的，什么事"
    assert len(calls) == 2
    assert sleeps == [0.5]
    attempts = tracer.named("llm.provider_attempt")
    assert len(attempts) == 2
    assert [attempt.attributes["llm.attempt"] for attempt in attempts] == [1, 2]
    assert attempts[0].attributes["llm.attempt.status_code"] == 429
    assert attempts[0].attributes["llm.attempt.retryable"] is True
    assert attempts[0].attributes["llm.attempt.outcome"] == "retryable_failure"
    assert attempts[1].attributes["llm.attempt.status_code"] == 200
    assert attempts[1].attributes["llm.attempt.outcome"] == "response_received"


async def test_retries_on_network_error() -> None:
    def handler(request: httpx.Request, call: int) -> httpx.Response:
        if call == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, json=OK_BODY)

    provider, sleeps, calls = provider_with(handler, max_retries=2)

    response = await provider.complete(REQUEST)

    assert response.text == "在的，什么事"
    assert len(calls) == 2
    assert len(sleeps) == 1


async def test_gives_up_after_max_retries() -> None:
    provider, sleeps, calls = provider_with(
        lambda request, call: httpx.Response(503, json={}), max_retries=1
    )

    with pytest.raises(LlmCallError) as captured:
        await provider.complete(REQUEST)

    assert captured.value.retryable is True
    assert captured.value.attempt_count == 2
    assert len(calls) == 2
    assert sleeps == [0.5]


async def test_client_error_is_not_retried() -> None:
    provider, sleeps, calls = provider_with(
        lambda request, call: httpx.Response(400, json={"error": "bad"}), max_retries=3
    )

    with pytest.raises(LlmCallError) as captured:
        await provider.complete(REQUEST)

    assert captured.value.retryable is False
    assert captured.value.status == 400
    assert captured.value.attempt_count == 1
    assert len(calls) == 1
    assert sleeps == []


async def test_malformed_response_is_retried() -> None:
    """200 但 body 不合预期 = 上游抖动，必须重试。

    2026-11-24 实测：一段约 20 分钟的窗口里 9 条消息因此被判
    `generation_failed:llm_unavailable` 后**永久丢弃**（两条是明确 @ 她的）。
    状态码是 200，所以不会走可重试分支；判死等于"这条消息永远没有回复"，
    而重试的最坏结果只是多花几次调用（有 ``max_attempts`` 兜底）。
    """
    provider, sleeps, calls = provider_with(
        lambda request, call: httpx.Response(200, json={"x": 1})
    )

    with pytest.raises(LlmCallError) as captured:
        await provider.complete(REQUEST)

    # **可重试标记是给上层看的**：provider 自己不重试坏 body（那是解析层，
    # 再解析同一份坏数据没意义），但上层拿到 retryable=True 会保持 pending
    # 重新走一轮完整调用——这正是"@ 她却被吞掉"要修的那条缝。
    assert captured.value.retryable is True
    assert len(calls) == 1
    assert not sleeps


async def test_missing_cache_fields_default_to_zero() -> None:
    body = {
        "model": "deepseek-flash",
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }
    provider, _, _ = provider_with(lambda request, call: httpx.Response(200, json=body))

    response = await provider.complete(REQUEST)

    assert response.usage.cached_tokens == 0
    assert response.usage.cache_hit_ratio == 0.0


async def test_empty_api_key_is_rejected() -> None:
    with pytest.raises(ValueError):
        DeepSeekProvider("")


# ---------------------------------------------------------------- 工具调用
#
# 2026-11-18 引入。两件事必须钉住：
# 1. `tools=()` 时请求体与引入之前**逐字一致**（否则无法回滚）；
# 2. 模型选择调用工具时 `content` 是 null，不能变成字符串 "None" 发出去。

from nexus.shared.application.llm import ToolCall, ToolSpec  # noqa: E402

TOOL_SPEC = ToolSpec(
    name="who_is",
    description="查一个人是谁",
    parameters={
        "type": "object",
        "properties": {"alias": {"type": "string"}},
        "required": ["alias"],
    },
)


def test_no_tools_keeps_the_payload_unchanged() -> None:
    provider, _, captured = provider_with(respond)

    asyncio.run(provider.complete(REQUEST))

    body = json.loads(captured[0].content)
    assert "tools" not in body
    assert "tool_choice" not in body


def test_tools_are_sent_and_tool_choice_defaults_to_auto() -> None:
    provider, _, captured = provider_with(respond)
    request = replace(REQUEST, tools=(TOOL_SPEC,))

    asyncio.run(provider.complete(request))

    body = json.loads(captured[0].content)
    assert body["tools"][0]["function"]["name"] == "who_is"
    assert body["tool_choice"] == "auto"
    assert body["tools"][0]["type"] == "function"


def test_tool_calls_are_parsed_and_text_is_empty_not_none_string() -> None:
    body = {
        "model": "deepseek-flash",
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "who_is", "arguments": '{"alias": "孪蛋"}'},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }
    provider, _, _ = provider_with(lambda request, _call: httpx.Response(200, json=body))

    response = asyncio.run(provider.complete(replace(REQUEST, tools=(TOOL_SPEC,))))

    assert response.text == ""
    assert response.tool_calls == (
        ToolCall(call_id="call_1", name="who_is", arguments='{"alias": "孪蛋"}'),
    )


def test_tool_round_trip_sends_back_call_id_and_assistant_tool_calls() -> None:
    provider, _, captured = provider_with(respond)
    call = ToolCall(call_id="call_1", name="who_is", arguments="{}")
    request = replace(
        REQUEST,
        tools=(TOOL_SPEC,),
        messages=(
            LlmMessage(role=LlmRole.USER, content="孪蛋是谁"),
            LlmMessage(role=LlmRole.ASSISTANT, content="", tool_calls=(call,)),
            LlmMessage(role=LlmRole.TOOL, content="张三", tool_call_id="call_1"),
        ),
    )

    asyncio.run(provider.complete(request))

    sent = json.loads(captured[0].content)["messages"]
    assert sent[1]["tool_calls"][0]["id"] == "call_1"
    assert sent[1]["content"] is None
    assert sent[2]["role"] == "tool"
    assert sent[2]["tool_call_id"] == "call_1"
