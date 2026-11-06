from __future__ import annotations

from datetime import UTC, datetime

import pytest

from nexus.shared.application.embedding import (
    EmbeddingCallError,
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingUsage,
)
from nexus.shared.application.llm import LlmResponse, LlmUsage
from nexus.shared.application.pricing import ModelPricing
from nexus.shared.application.rerank import (
    RerankCallError,
    RerankDocument,
    RerankHit,
    RerankRequest,
    RerankResponse,
)
from nexus.shared.infra.model_call_tracing import (
    TracedEmbeddingProvider,
    TracedRerankerProvider,
)
from nexus.shared.infra.tracing import InMemoryTracer

NOW = datetime(2026, 11, 4, tzinfo=UTC)


class Clock:
    def now(self) -> datetime:
        return NOW


class Ledger:
    def __init__(self) -> None:
        self.started: list[dict[str, object]] = []
        self.finished: list[dict[str, object]] = []

    async def start(
        self, *, purpose: str, provider: str, model: str, now: datetime, trace_id: str | None
    ) -> str:
        self.started.append(
            {
                "purpose": purpose,
                "provider": provider,
                "model": model,
                "now": now,
                "trace_id": trace_id,
            }
        )
        return f"call-{len(self.started)}"

    async def finish(
        self,
        call_id: str,
        *,
        now: datetime,
        response: LlmResponse | None = None,
        pricing: ModelPricing | None = None,
        error: BaseException | None = None,
        attempt_count: int | None = None,
        response_model: str | None = None,
        usage: LlmUsage | None = None,
        success: bool = False,
    ) -> None:
        self.finished.append(
            {
                "call_id": call_id,
                "now": now,
                "response": response,
                "pricing": pricing,
                "error": error,
                "attempt_count": attempt_count,
                "response_model": response_model,
                "usage": usage,
                "success": success,
            }
        )


class Embedding:
    model_id = "BAAI/bge-m3"
    model_revision = "r1"
    dimension = 2

    def __init__(self, *, failure: Exception | None = None) -> None:
        self.failure = failure
        self.requests: list[EmbeddingRequest] = []

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        self.requests.append(request)
        if self.failure is not None:
            raise self.failure
        return EmbeddingResponse(
            vectors=((1.0, 0.0),),
            model_id=self.model_id,
            model_revision=self.model_revision,
            dimension=self.dimension,
            usage=EmbeddingUsage(input_tokens=8),
            latency_ms=7,
        )


class Reranker:
    model_id = "BAAI/bge-reranker-v2-m3"

    def __init__(self, *, failure: Exception | None = None) -> None:
        self.failure = failure
        self.requests: list[RerankRequest] = []

    async def rerank(self, request: RerankRequest) -> RerankResponse:
        self.requests.append(request)
        if self.failure is not None:
            raise self.failure
        return RerankResponse(
            hits=(RerankHit(doc_id=request.documents[0].doc_id, score=0.9),),
            attempt_count=3,
        )


async def test_embedding_tracing_records_tokens_but_keeps_cost_unknown() -> None:
    raw = Embedding()
    ledger = Ledger()
    tracer = InMemoryTracer()
    provider = TracedEmbeddingProvider(raw, tracer, Clock(), ledger=ledger)

    response = await provider.embed(EmbeddingRequest(inputs=("private source text",)))

    span = tracer.named("embedding.embed")[0]
    assert response.usage.input_tokens == 8
    assert span.attributes["embedding.input_tokens"] == 8
    assert span.attributes["embedding.cost_status"] == "unknown"
    assert "private source text" not in repr(span.attributes)
    assert ledger.started[0]["purpose"] == "embedding"
    assert ledger.finished[0]["response_model"] == raw.model_id
    assert ledger.finished[0]["usage"] == LlmUsage(input_tokens=8)
    assert ledger.finished[0]["success"] is True
    assert ledger.finished[0]["pricing"] is None


async def test_rerank_tracing_records_counts_without_document_text() -> None:
    raw = Reranker()
    ledger = Ledger()
    tracer = InMemoryTracer()
    provider = TracedRerankerProvider(raw, tracer, Clock(), ledger=ledger)
    request = RerankRequest(
        query="private query",
        documents=(RerankDocument(doc_id="m1", text="private document"),),
    )

    result = await provider.rerank(request)

    span = tracer.named("rerank.rerank")[0]
    assert result.hits[0].doc_id == "m1"
    assert span.attributes["rerank.document_count"] == 1
    assert span.attributes["rerank.result_count"] == 1
    assert span.attributes["rerank.cost_status"] == "unknown"
    assert span.attributes["rerank.attempt_count"] == 3
    assert "private query" not in repr(span.attributes)
    assert "private document" not in repr(span.attributes)
    assert ledger.started[0]["purpose"] == "rerank"
    assert ledger.finished[0]["success"] is True
    assert ledger.finished[0]["usage"] is None
    assert ledger.finished[0]["pricing"] is None


async def test_embedding_failure_is_traced_and_propagated() -> None:
    provider = Embedding(failure=EmbeddingCallError("synthetic", retryable=True))
    ledger = Ledger()
    tracer = InMemoryTracer()
    traced = TracedEmbeddingProvider(provider, tracer, Clock(), ledger=ledger)

    with pytest.raises(EmbeddingCallError):
        await traced.embed(EmbeddingRequest(inputs=("synthetic",)))

    assert tracer.named("embedding.embed")[0].status == "error"
    assert ledger.finished[0]["error"] is not None
    assert ledger.finished[0]["success"] is False


async def test_rerank_failure_is_traced_and_propagated() -> None:
    provider = Reranker(failure=RerankCallError("synthetic", retryable=True))
    ledger = Ledger()
    tracer = InMemoryTracer()
    traced = TracedRerankerProvider(provider, tracer, Clock(), ledger=ledger)

    with pytest.raises(RerankCallError):
        await traced.rerank(
            RerankRequest(
                query="synthetic",
                documents=(RerankDocument(doc_id="m1", text="synthetic"),),
            )
        )

    assert tracer.named("rerank.rerank")[0].status == "error"
    assert ledger.finished[0]["error"] is not None
    assert ledger.finished[0]["success"] is False
