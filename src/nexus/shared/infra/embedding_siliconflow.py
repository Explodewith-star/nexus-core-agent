"""硅基流动（SiliconFlow）的 Embedding 与 Rerank 适配器。

只依赖 httpx，不引入供应商 SDK。协议是 OpenAI 兼容的
``POST /embeddings`` 与自有的 ``POST /rerank``。

失败语义（与 ``DeepSeekProvider`` 保持一致）：

* 429 / 5xx / 超时 / 网络异常 → **可重试**；
* 其余 4xx → **不可重试**。其中 **402 额度不足** 是最需要单独说清的一个：
  重试一万次余额也不会变多，只会把日志刷满并把整条链路拖慢，
  所以它被明确归到不可重试一侧。

``model_revision`` 用供应商侧的模型名兜底：它至少在"换成别的模型"时一定
变化，足以阻止新旧向量被混用。真正的权重版本号供应商不提供，
这一点在选型文档 §11 里已列为待办（须以模型卡为准）。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from nexus.shared.application.embedding import (
    DEFAULT_EMBEDDING_DIM,
    EmbeddingCallError,
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingUsage,
)
from nexus.shared.application.rerank import (
    RerankCallError,
    RerankHit,
    RerankRequest,
    RerankResponse,
)
from nexus.shared.application.tracing import Tracer, observe_span

DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-m3"
DEFAULT_RERANK_MODEL = "BAAI/bge-reranker-v2-m3"

_RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})

Sleeper = Callable[[float], Awaitable[None]]


def _is_retryable(status: int) -> bool:
    return status in _RETRYABLE_STATUS


class SiliconFlowEmbeddingProvider:
    """``IEmbeddingProvider`` 的硅基流动实现。"""

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_EMBEDDING_MODEL,
        base_url: str = DEFAULT_BASE_URL,
        dimension: int = DEFAULT_EMBEDDING_DIM,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        base_backoff_seconds: float = 0.5,
        client: httpx.AsyncClient | None = None,
        sleep: Sleeper | None = None,
        tracer: Tracer | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("缺少硅基流动 API Key")
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._dimension = dimension
        self._max_retries = max_retries
        self._base_backoff = base_backoff_seconds
        self._client = client or httpx.AsyncClient(timeout=timeout_seconds)
        self._sleep: Sleeper = sleep or asyncio.sleep
        self._tracer = tracer

    @property
    def model_id(self) -> str:
        return self._model

    @property
    def model_revision(self) -> str:
        return self._model

    @property
    def dimension(self) -> int:
        return self._dimension

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        if not request.inputs:
            return EmbeddingResponse(
                vectors=(),
                model_id=self.model_id,
                model_revision=self.model_revision,
                dimension=self._dimension,
                attempt_count=0,
            )

        payload = {
            "model": request.model or self._model,
            "input": list(request.inputs),
            "encoding_format": "float",
        }
        started = time.perf_counter()
        attempt = 0
        last_error: EmbeddingCallError | None = None

        while attempt <= self._max_retries:
            attempt += 1
            request_started = time.perf_counter()
            response: httpx.Response | None = None
            network_error: httpx.HTTPError | None = None
            with observe_span(
                self._tracer,
                "model.provider_attempt",
                {
                    "model.provider": "siliconflow",
                    "model.capability": "embedding",
                    "model.name": request.model or self._model,
                    "model.attempt": attempt,
                },
            ) as span:
                try:
                    response = await self._client.post(
                        f"{self._base_url}/embeddings",
                        headers={"Authorization": f"Bearer {self._api_key}"},
                        json=payload,
                    )
                except httpx.HTTPError as exc:
                    network_error = exc
                    if span is not None:
                        span.set_attributes(
                            {
                                "model.attempt.outcome": "network_error",
                                "model.attempt.retryable": True,
                                "model.attempt.error_type": type(exc).__name__,
                                "model.attempt.latency_ms": int(
                                    (time.perf_counter() - request_started) * 1000
                                ),
                            }
                        )
                else:
                    retryable = _is_retryable(response.status_code)
                    if span is not None:
                        span.set_attributes(
                            {
                                "model.attempt.status_code": response.status_code,
                                "model.attempt.retryable": retryable,
                                "model.attempt.outcome": (
                                    "retryable_failure"
                                    if retryable
                                    else "rejected"
                                    if response.status_code >= 400
                                    else "response_received"
                                ),
                                "model.attempt.latency_ms": int(
                                    (time.perf_counter() - request_started) * 1000
                                ),
                            }
                        )
            if response is None:
                if network_error is None:
                    raise RuntimeError(
                        "Embedding request ended without a response or network error"
                    )
                last_error = EmbeddingCallError(
                    f"网络异常：{network_error}", retryable=True, attempt_count=attempt
                )
                await self._backoff(attempt)
                continue

            if _is_retryable(response.status_code):
                last_error = EmbeddingCallError(
                    f"服务端可重试错误：{response.status_code}",
                    retryable=True,
                    status=response.status_code,
                    attempt_count=attempt,
                )
                await self._backoff(attempt)
                continue

            if response.status_code >= 400:
                raise EmbeddingCallError(
                    _describe_failure(response),
                    retryable=False,
                    status=response.status_code,
                    attempt_count=attempt,
                )

            return self._parse(
                response,
                request=request,
                latency_ms=int((time.perf_counter() - started) * 1000),
                attempt_count=attempt,
            )

        raise last_error or EmbeddingCallError("调用失败且无详细错误", retryable=True)

    # ------------------------------------------------------------------ 内部
    def _parse(
        self,
        response: httpx.Response,
        *,
        request: EmbeddingRequest,
        latency_ms: int,
        attempt_count: int,
    ) -> EmbeddingResponse:
        try:
            body: Any = response.json()
            data = body["data"]
            # 供应商不保证按输入顺序返回，但每条带 index；按 index 重排，
            # 否则"N 条向量对应 N 条文本"这个前提就断了。
            ordered = sorted(data, key=lambda item: int(item.get("index", 0)))
            vectors = tuple(tuple(float(value) for value in item["embedding"]) for item in ordered)
            usage_raw: Any = body.get("usage") or {}
        except (KeyError, TypeError, ValueError) as exc:
            raise EmbeddingCallError(
                f"响应格式异常：{exc}", retryable=False, attempt_count=attempt_count
            ) from exc

        if len(vectors) != len(request.inputs):
            raise EmbeddingCallError(
                f"向量条数与输入不符：{len(vectors)} != {len(request.inputs)}",
                retryable=False,
                attempt_count=attempt_count,
            )

        dimension = len(vectors[0]) if vectors else self._dimension
        return EmbeddingResponse(
            vectors=vectors,
            model_id=str(body.get("model") or self._model),
            model_revision=self._model,
            dimension=dimension,
            usage=EmbeddingUsage(
                input_tokens=int(
                    usage_raw.get("prompt_tokens") or usage_raw.get("total_tokens") or 0
                )
            ),
            latency_ms=latency_ms,
            attempt_count=attempt_count,
        )

    async def _backoff(self, attempt: int) -> None:
        if attempt > self._max_retries:
            return
        await self._sleep(self._base_backoff * (2 ** (attempt - 1)))

    async def aclose(self) -> None:
        await self._client.aclose()


class SiliconFlowRerankerProvider:
    """``IRerankerProvider`` 的硅基流动实现。"""

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_RERANK_MODEL,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        base_backoff_seconds: float = 0.5,
        client: httpx.AsyncClient | None = None,
        sleep: Sleeper | None = None,
        tracer: Tracer | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("缺少硅基流动 API Key")
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._max_retries = max_retries
        self._base_backoff = base_backoff_seconds
        self._client = client or httpx.AsyncClient(timeout=timeout_seconds)
        self._sleep: Sleeper = sleep or asyncio.sleep
        self._tracer = tracer

    @property
    def model_id(self) -> str:
        return self._model

    async def rerank(self, request: RerankRequest) -> RerankResponse:
        if not request.documents:
            return RerankResponse(hits=(), attempt_count=0)

        payload: dict[str, Any] = {
            "model": request.model or self._model,
            "query": request.query,
            "documents": [document.text for document in request.documents],
        }
        if request.top_n is not None:
            payload["top_n"] = request.top_n

        attempt = 0
        last_error: RerankCallError | None = None

        while attempt <= self._max_retries:
            attempt += 1
            request_started = time.perf_counter()
            response: httpx.Response | None = None
            network_error: httpx.HTTPError | None = None
            with observe_span(
                self._tracer,
                "model.provider_attempt",
                {
                    "model.provider": "siliconflow",
                    "model.capability": "rerank",
                    "model.name": request.model or self._model,
                    "model.attempt": attempt,
                },
            ) as span:
                try:
                    response = await self._client.post(
                        f"{self._base_url}/rerank",
                        headers={"Authorization": f"Bearer {self._api_key}"},
                        json=payload,
                    )
                except httpx.HTTPError as exc:
                    network_error = exc
                    if span is not None:
                        span.set_attributes(
                            {
                                "model.attempt.outcome": "network_error",
                                "model.attempt.retryable": True,
                                "model.attempt.error_type": type(exc).__name__,
                                "model.attempt.latency_ms": int(
                                    (time.perf_counter() - request_started) * 1000
                                ),
                            }
                        )
                else:
                    retryable = _is_retryable(response.status_code)
                    if span is not None:
                        span.set_attributes(
                            {
                                "model.attempt.status_code": response.status_code,
                                "model.attempt.retryable": retryable,
                                "model.attempt.outcome": (
                                    "retryable_failure"
                                    if retryable
                                    else "rejected"
                                    if response.status_code >= 400
                                    else "response_received"
                                ),
                                "model.attempt.latency_ms": int(
                                    (time.perf_counter() - request_started) * 1000
                                ),
                            }
                        )
            if response is None:
                if network_error is None:
                    raise RuntimeError("Rerank request ended without a response or network error")
                last_error = RerankCallError(
                    f"网络异常：{network_error}", retryable=True, attempt_count=attempt
                )
                await self._backoff(attempt)
                continue

            if _is_retryable(response.status_code):
                last_error = RerankCallError(
                    f"服务端可重试错误：{response.status_code}",
                    retryable=True,
                    status=response.status_code,
                    attempt_count=attempt,
                )
                await self._backoff(attempt)
                continue

            if response.status_code >= 400:
                raise RerankCallError(
                    _describe_failure(response),
                    retryable=False,
                    status=response.status_code,
                    attempt_count=attempt,
                )

            return self._parse(response, request=request, attempt_count=attempt)

        raise last_error or RerankCallError("调用失败且无详细错误", retryable=True)

    def _parse(
        self, response: httpx.Response, *, request: RerankRequest, attempt_count: int
    ) -> RerankResponse:
        try:
            body: Any = response.json()
            results = body["results"]
        except (KeyError, TypeError, ValueError) as exc:
            raise RerankCallError(
                f"响应格式异常：{exc}", retryable=False, attempt_count=attempt_count
            ) from exc

        # 供应商返回的是下标，不是 id。越界直接丢弃而不是抛错：
        # 一条脏结果不该让整次检索失败。
        hits: list[RerankHit] = []
        for item in results:
            try:
                index = int(item["index"])
                score = float(item["relevance_score"])
            except (KeyError, TypeError, ValueError) as exc:
                raise RerankCallError(
                    f"响应格式异常：{exc}", retryable=False, attempt_count=attempt_count
                ) from exc
            if 0 <= index < len(request.documents):
                hits.append(RerankHit(doc_id=request.documents[index].doc_id, score=score))
        return RerankResponse(hits=tuple(hits), attempt_count=attempt_count)

    async def _backoff(self, attempt: int) -> None:
        if attempt > self._max_retries:
            return
        await self._sleep(self._base_backoff * (2 ** (attempt - 1)))

    async def aclose(self) -> None:
        await self._client.aclose()


def _describe_failure(response: httpx.Response) -> str:
    """把"额度不足"翻译成人能直接行动的话。

    供应商的原始信息是 ``Sorry, your account balance is insufficient``，
    看到它的人第一反应是"是不是 key 配错了"。这里补一句归因。
    """
    detail = response.text[:300]
    if response.status_code == 402:
        return f"账户额度不足（Key 有效，需充值）：{response.status_code} {detail}"
    return f"请求被拒绝：{response.status_code} {detail}"
