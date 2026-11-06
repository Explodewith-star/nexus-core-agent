"""硅基流动适配器的单元测试。

全部用 ``httpx.MockTransport``，不联网、不花钱。要证明的是**失败语义**，
而不是"能调通"——能调通只需要一次人工验证，而"429 重试、402 不重试"
这种东西一旦错了，症状是"线上一直在重试却不报错"或者"偶发抖动直接放弃"。
"""

from __future__ import annotations

import json

import httpx
import pytest

from nexus.shared.application.embedding import (
    EmbeddingCallError,
    EmbeddingRequest,
)
from nexus.shared.application.rerank import (
    RerankCallError,
    RerankDocument,
    RerankRequest,
)
from nexus.shared.infra.embedding_siliconflow import (
    SiliconFlowEmbeddingProvider,
    SiliconFlowRerankerProvider,
)
from nexus.shared.infra.tracing import InMemoryTracer

DIM = 8


def embedding_client(handler) -> httpx.AsyncClient:  # type: ignore[no-untyped-def]
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def embed_body(count: int, *, dimension: int = DIM) -> dict[str, object]:
    return {
        "model": "BAAI/bge-m3",
        "data": [
            {"index": index, "embedding": [float(index)] * dimension} for index in range(count)
        ],
        "usage": {"prompt_tokens": 7, "total_tokens": 7},
    }


def make_provider(
    client: httpx.AsyncClient, *, retries: int = 2, tracer: InMemoryTracer | None = None
) -> SiliconFlowEmbeddingProvider:
    return SiliconFlowEmbeddingProvider(
        "sk-test",
        model="BAAI/bge-m3",
        dimension=DIM,
        client=client,
        max_retries=retries,
        sleep=_no_sleep,
        tracer=tracer,
    )


async def _no_sleep(seconds: float) -> None:
    return None


# ---------------------------------------------------------------- Embedding


async def test_embed_returns_vectors_in_input_order() -> None:
    """供应商不保证按输入顺序返回，必须按 index 重排。

    顺序错位的后果不是报错，而是"向量和文本对不上"，检索结果看起来
    只是"不太准"——这类错最难查。
    """
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        body = embed_body(2)
        # 故意倒序返回
        body["data"] = list(reversed(body["data"]))  # type: ignore[call-overload]
        return httpx.Response(200, json=body)

    provider = make_provider(embedding_client(handler))
    response = await provider.embed(EmbeddingRequest(inputs=("第一句", "第二句")))

    assert seen[0]["input"] == ["第一句", "第二句"]
    assert response.vectors == ((0.0,) * DIM, (1.0,) * DIM)
    assert response.dimension == DIM
    assert response.usage.input_tokens == 7


async def test_insufficient_quota_is_not_retryable() -> None:
    """402 必须判为不可重试：重试一万次余额也不会变多。"""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            402, json={"code": 30001, "message": "Sorry, your account balance is insufficient"}
        )

    provider = make_provider(embedding_client(handler))
    with pytest.raises(EmbeddingCallError) as excinfo:
        await provider.embed(EmbeddingRequest(inputs=("x",)))

    assert excinfo.value.retryable is False
    assert excinfo.value.status == 402
    assert calls == 1, "不可重试的错误不该被重试"
    assert "额度" in str(excinfo.value)


async def test_rate_limit_is_retried_then_succeeds() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, json={"message": "rate limited"})
        return httpx.Response(200, json=embed_body(1))

    tracer = InMemoryTracer()
    provider = make_provider(embedding_client(handler), tracer=tracer)
    response = await provider.embed(EmbeddingRequest(inputs=("x",)))

    assert attempts == 2
    assert len(response.vectors) == 1
    assert response.attempt_count == 2
    attempt_spans = tracer.named("model.provider_attempt")
    assert len(attempt_spans) == 2
    assert attempt_spans[0].attributes["model.capability"] == "embedding"
    assert attempt_spans[0].attributes["model.attempt.status_code"] == 429
    assert attempt_spans[0].attributes["model.attempt.retryable"] is True
    assert attempt_spans[1].attributes["model.attempt.status_code"] == 200


async def test_server_error_exhausts_retries_and_reports_retryable() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, json={"message": "unavailable"})

    provider = make_provider(embedding_client(handler), retries=2)
    with pytest.raises(EmbeddingCallError) as excinfo:
        await provider.embed(EmbeddingRequest(inputs=("x",)))

    assert excinfo.value.retryable is True
    assert excinfo.value.attempt_count == 3
    assert attempts == 3, "max_retries=2 表示首次 + 2 次重试"


async def test_rerank_rate_limit_retry_count_is_returned() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, json={"message": "rate limited"})
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.8}]})

    reranker = make_reranker(embedding_client(handler))
    result = await reranker.rerank(
        RerankRequest(query="q", documents=(RerankDocument(doc_id="m1", text="t"),))
    )

    assert result.hits[0].doc_id == "m1"
    assert result.attempt_count == 2


async def test_vector_count_mismatch_is_rejected() -> None:
    """条数对不上必须报错，不能悄悄截断——那会让一半文本没有向量，
    表现为"某些消息永远召不回来"。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=embed_body(1))

    provider = make_provider(embedding_client(handler))
    with pytest.raises(EmbeddingCallError) as excinfo:
        await provider.embed(EmbeddingRequest(inputs=("a", "b")))

    assert excinfo.value.retryable is False


async def test_empty_input_makes_no_call() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("空输入不该发起请求")

    provider = make_provider(embedding_client(handler))
    response = await provider.embed(EmbeddingRequest(inputs=()))

    assert response.vectors == ()


# ------------------------------------------------------------------- Rerank


def make_reranker(client: httpx.AsyncClient):  # type: ignore[no-untyped-def]
    return SiliconFlowRerankerProvider(
        "sk-test",
        model="BAAI/bge-reranker-v2-m3",
        client=client,
        max_retries=1,
        sleep=_no_sleep,
    )


async def test_rerank_rate_limit_retry_returns_attempt_count() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, json={"message": "rate limited"})
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.8}]})

    tracer = InMemoryTracer()
    reranker = SiliconFlowRerankerProvider(
        "sk-test",
        model="BAAI/bge-reranker-v2-m3",
        client=embedding_client(handler),
        max_retries=1,
        sleep=_no_sleep,
        tracer=tracer,
    )
    result = await reranker.rerank(
        RerankRequest(query="q", documents=(RerankDocument(doc_id="m1", text="t"),))
    )

    assert result.hits[0].doc_id == "m1"
    assert result.attempt_count == 2
    attempt_spans = tracer.named("model.provider_attempt")
    assert len(attempt_spans) == 2
    assert attempt_spans[0].attributes["model.capability"] == "rerank"
    assert attempt_spans[0].attributes["model.attempt.status_code"] == 429
    assert attempt_spans[1].attributes["model.attempt.status_code"] == 200


async def test_rerank_maps_index_back_to_doc_id() -> None:
    """供应商返回的是下标，调用方要的是 doc_id。映射错了会把不相关的
    内容当成最相关，比不排序更糟。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 2, "relevance_score": 0.9},
                    {"index": 0, "relevance_score": 0.4},
                ]
            },
        )

    reranker = make_reranker(embedding_client(handler))
    hits = await reranker.rerank(
        RerankRequest(
            query="他喜欢什么",
            documents=(
                RerankDocument(doc_id="m1", text="今天加班"),
                RerankDocument(doc_id="m2", text="明天开会"),
                RerankDocument(doc_id="m3", text="我在学摄影"),
            ),
            top_n=2,
        )
    )

    assert [(hit.doc_id, hit.score) for hit in hits.hits] == [("m3", 0.9), ("m1", 0.4)]
    assert hits.attempt_count == 1


async def test_rerank_drops_out_of_range_index() -> None:
    """一条脏结果不该让整次检索失败。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 0, "relevance_score": 0.8},
                    {"index": 99, "relevance_score": 0.7},
                ]
            },
        )

    reranker = make_reranker(embedding_client(handler))
    hits = await reranker.rerank(
        RerankRequest(query="q", documents=(RerankDocument(doc_id="m1", text="t"),))
    )

    assert [hit.doc_id for hit in hits.hits] == ["m1"]
    assert hits.attempt_count == 1


async def test_rerank_quota_error_is_not_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"message": "insufficient"})

    reranker = make_reranker(embedding_client(handler))
    with pytest.raises(RerankCallError) as excinfo:
        await reranker.rerank(
            RerankRequest(query="q", documents=(RerankDocument(doc_id="m1", text="t"),))
        )

    assert excinfo.value.retryable is False
    assert excinfo.value.attempt_count == 1


async def test_rerank_empty_documents_makes_no_call() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("空候选不该发起请求")

    reranker = make_reranker(embedding_client(handler))
    empty = await reranker.rerank(RerankRequest(query="q", documents=()))
    assert empty.hits == () and empty.attempt_count == 0
