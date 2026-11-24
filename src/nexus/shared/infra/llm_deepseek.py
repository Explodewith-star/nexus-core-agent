"""DeepSeek 官方 API 适配器（OpenAI 兼容协议）。

要点：

* 只依赖 httpx，不引入供应商 SDK；
* 429 / 5xx / 超时判定为**可重试**，4xx（除 429）判定为**不可重试**；
* 解析 ``usage.prompt_cache_hit_tokens``，把缓存命中率暴露给上层——
  这是"Prompt 前缀是否真的稳定"的唯一客观证据；
* 退避函数可注入，测试中不必真的等待。
"""

from __future__ import annotations

import asyncio
import base64
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from nexus.shared.application.llm import (
    LlmCallError,
    LlmRequest,
    LlmResponse,
    LlmRole,
    LlmUsage,
    ToolCall,
)
from nexus.shared.application.tracing import Tracer, observe_span

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"

_RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})

Sleeper = Callable[[float], Awaitable[None]]


class DeepSeekProvider:
    """DeepSeek 官方 API。支持切换 base_url 以复用其他 OpenAI 兼容服务。"""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        default_model: str = DEFAULT_MODEL,
        timeout_seconds: float = 60.0,
        max_retries: int = 2,
        base_backoff_seconds: float = 0.5,
        client: httpx.AsyncClient | None = None,
        sleep: Sleeper | None = None,
        tracer: Tracer | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("缺少 API Key")
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._default_model = default_model
        self._max_retries = max_retries
        self._base_backoff = base_backoff_seconds
        self._client = client or httpx.AsyncClient(timeout=timeout_seconds)
        self._sleep: Sleeper = sleep or asyncio.sleep
        self._tracer = tracer

    async def complete(self, request: LlmRequest) -> LlmResponse:
        payload = self._build_payload(request)
        attempt = 0
        last_error: LlmCallError | None = None

        while attempt <= self._max_retries:
            attempt += 1
            started = time.perf_counter()
            response: httpx.Response | None = None
            with observe_span(
                self._tracer,
                "llm.provider_attempt",
                {"llm.provider": "deepseek", "llm.model": request.model, "llm.attempt": attempt},
            ) as span:
                network_error: httpx.HTTPError | None = None
                try:
                    response = await self._client.post(
                        f"{self._base_url}/chat/completions",
                        headers={
                            "Authorization": f"Bearer {self._api_key}",
                            "Content-Type": "application/json",
                        },
                        json=payload,
                    )
                except httpx.HTTPError as exc:
                    network_error = exc
                    if span is not None:
                        span.set_attributes(
                            {
                                "llm.attempt.outcome": "network_error",
                                "llm.attempt.retryable": True,
                                "llm.attempt.error_type": type(exc).__name__,
                                "llm.attempt.latency_ms": int(
                                    (time.perf_counter() - started) * 1000
                                ),
                            }
                        )
                else:
                    retryable = response.status_code in _RETRYABLE_STATUS
                    if span is not None:
                        span.set_attributes(
                            {
                                "llm.attempt.status_code": response.status_code,
                                "llm.attempt.retryable": retryable,
                                "llm.attempt.outcome": (
                                    "retryable_failure"
                                    if retryable
                                    else "rejected"
                                    if response.status_code >= 400
                                    else "response_received"
                                ),
                                "llm.attempt.latency_ms": int(
                                    (time.perf_counter() - started) * 1000
                                ),
                            }
                        )
            if response is None:
                if network_error is None:
                    raise RuntimeError("HTTP attempt ended without a response or network error")
                last_error = LlmCallError(
                    f"网络异常：{network_error}", retryable=True, attempt_count=attempt
                )
                await self._backoff(attempt)
                continue

            if response.status_code in _RETRYABLE_STATUS:
                last_error = LlmCallError(
                    f"服务端可重试错误：{response.status_code}",
                    retryable=True,
                    status=response.status_code,
                    attempt_count=attempt,
                )
                await self._backoff(attempt)
                continue

            if response.status_code >= 400:
                raise LlmCallError(
                    f"请求被拒绝：{response.status_code} {response.text[:300]}",
                    retryable=False,
                    status=response.status_code,
                    attempt_count=attempt,
                )

            return self._parse(
                response,
                latency_ms=int((time.perf_counter() - started) * 1000),
                attempt_count=attempt,
            )

        raise last_error or LlmCallError("调用失败且无详细错误", retryable=True)

    # ------------------------------------------------------------------ 内部
    def _build_payload(self, request: LlmRequest) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        for message in request.messages:
            content: str | list[dict[str, Any]] = message.content
            if message.images:
                if message.role is not LlmRole.USER:
                    raise LlmCallError(
                        "图片只能出现在 user 消息中", retryable=False, attempt_count=0
                    )
                if (request.model or self._default_model) != "deepseek-flash":
                    raise LlmCallError(
                        "当前模型未启用原生图片能力", retryable=False, attempt_count=0
                    )
                content = [{"type": "text", "text": message.content}]
                for image in message.images:
                    if image.mime_type not in {"image/png", "image/jpeg"} or not image.data:
                        raise LlmCallError("图片输入格式无效", retryable=False, attempt_count=0)
                    content.extend(
                        [
                            {
                                "type": "text",
                                "text": f"以下图片来源：msg:{image.source_message_id}",
                            },
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:{image.mime_type};base64,"
                                    + base64.b64encode(image.data).decode("ascii"),
                                    "detail": "high",
                                },
                            },
                        ]
                    )
            wire: dict[str, Any] = {"role": message.role.value, "content": content}
            if message.tool_calls:
                # assistant 轮：把它想调用的工具原样回传，否则下一轮无法对齐
                # tool_call_id，模型会报 "tool_call_id not found"。
                wire["tool_calls"] = [
                    {
                        "id": call.call_id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": call.arguments or "{}"},
                    }
                    for call in message.tool_calls
                ]
                if not wire["content"]:
                    wire["content"] = None
            if message.tool_call_id:
                wire["tool_call_id"] = message.tool_call_id
            messages.append(wire)
        payload: dict[str, Any] = {
            "model": request.model or self._default_model,
            "messages": messages,
            "temperature": request.temperature,
            "stream": False,
        }
        if request.max_output_tokens is not None:
            payload["max_tokens"] = request.max_output_tokens
        if request.json_mode:
            payload["response_format"] = {"type": "json_object"}
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": spec.name,
                        "description": spec.description,
                        "parameters": dict(spec.parameters) or {"type": "object", "properties": {}},
                    },
                }
                for spec in request.tools
            ]
            payload["tool_choice"] = request.tool_choice
        return payload

    def _parse(
        self, response: httpx.Response, *, latency_ms: int, attempt_count: int
    ) -> LlmResponse:
        try:
            body: Any = response.json()
            choice = body["choices"][0]
            raw_message = choice["message"]
            # 模型选择调用工具时 content 是 null，str(None) 会变成字符串 "None"
            # 并被上层当成真实回复发出去。
            text = "" if raw_message.get("content") is None else str(raw_message["content"])
            finish_reason = choice.get("finish_reason")
            usage_raw: Any = body.get("usage") or {}
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            # **200 但 body 不合预期 = 上游抖动，不是我们的错**，必须可重试。
            # 2026-11-24 实测：一段约 20 分钟的窗口里 9 条消息被判
            # `generation_failed:llm_unavailable` 后**永久丢弃**（其中两条是
            # 明确 @ 她的）。HTTP 状态是 200（不是 429/5xx，所以不可能走可重试
            # 分支），只是 body 被截断/换成了别的形态——这正是过载时的典型表现。
            # 判成不可重试的代价是"这条消息永远没有回复"，而重试的最坏结果
            # 只是多花几次调用（有 max_attempts 兜底）。
            raise LlmCallError(
                f"响应格式异常：{exc}", retryable=True, attempt_count=attempt_count
            ) from exc

        usage = LlmUsage(
            input_tokens=int(usage_raw.get("prompt_tokens") or 0),
            cached_tokens=int(usage_raw.get("prompt_cache_hit_tokens") or 0),
            output_tokens=int(usage_raw.get("completion_tokens") or 0),
        )
        calls: list[ToolCall] = []
        for raw in raw_message.get("tool_calls") or ():
            try:
                function = raw.get("function") or {}
                calls.append(
                    ToolCall(
                        call_id=str(raw.get("id") or ""),
                        name=str(function.get("name") or ""),
                        arguments=str(function.get("arguments") or ""),
                    )
                )
            except (AttributeError, TypeError):
                # 形状不对就丢弃这一条，不猜。
                continue
        return LlmResponse(
            text=text,
            model=str(body.get("model") or self._default_model),
            usage=usage,
            finish_reason=None if finish_reason is None else str(finish_reason),
            latency_ms=latency_ms,
            attempt_count=attempt_count,
            tool_calls=tuple(call for call in calls if call.call_id and call.name),
        )

    async def _backoff(self, attempt: int) -> None:
        if attempt > self._max_retries:
            return
        await self._sleep(self._base_backoff * (2 ** (attempt - 1)))

    async def aclose(self) -> None:
        await self._client.aclose()
