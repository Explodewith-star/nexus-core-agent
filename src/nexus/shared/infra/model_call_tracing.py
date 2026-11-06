"""Content-free tracing for embedding and reranking provider calls."""

from __future__ import annotations

from datetime import datetime

from nexus.shared.application.clock import Clock
from nexus.shared.application.embedding import (
    EmbeddingCallError,
    EmbeddingRequest,
    EmbeddingResponse,
    IEmbeddingProvider,
)
from nexus.shared.application.llm import LlmUsage
from nexus.shared.application.rerank import (
    IRerankerProvider,
    RerankCallError,
    RerankRequest,
    RerankResponse,
)
from nexus.shared.application.tracing import Tracer
from nexus.shared.infra.llm_tracing import LlmCallLedger


class TracedEmbeddingProvider:
    def __init__(
        self,
        inner: IEmbeddingProvider,
        tracer: Tracer,
        clock: Clock,
        *,
        ledger: LlmCallLedger | None = None,
        provider_name: str = "siliconflow",
    ) -> None:
        self._inner = inner
        self._tracer = tracer
        self._clock = clock
        self._ledger = ledger
        self._provider_name = provider_name

    @property
    def model_id(self) -> str:
        return self._inner.model_id

    @property
    def model_revision(self) -> str:
        return self._inner.model_revision

    @property
    def dimension(self) -> int:
        return self._inner.dimension

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        if not request.inputs:
            return await self._inner.embed(request)

        model = request.model or self.model_id
        started = self._clock.now()
        with self._tracer.span(
            "embedding.embed",
            {
                "model.provider": self._provider_name,
                "model.name": model,
                "embedding.input_count": len(request.inputs),
                "model.cost_status": "unknown",
            },
        ) as span:
            call_id = (
                await self._ledger.start(
                    purpose="embedding",
                    provider=self._provider_name,
                    model=model,
                    now=started,
                    trace_id=self._tracer.trace_id,
                )
                if self._ledger is not None
                else None
            )
            try:
                response = await self._inner.embed(request)
            except BaseException as error:
                attempt_count = (
                    error.attempt_count if isinstance(error, EmbeddingCallError) else None
                )
                if self._ledger is not None and call_id is not None:
                    await self._ledger.finish(
                        call_id,
                        now=self._clock.now(),
                        error=error,
                        attempt_count=attempt_count,
                    )
                if span is not None and attempt_count is not None:
                    span.set_attribute("embedding.attempt_count", attempt_count)
                raise

            usage = (
                LlmUsage(input_tokens=response.usage.input_tokens)
                if response.usage.input_tokens > 0
                else None
            )
            if self._ledger is not None and call_id is not None:
                await self._ledger.finish(
                    call_id,
                    now=self._clock.now(),
                    response_model=response.model_id,
                    usage=usage,
                    success=True,
                    attempt_count=response.attempt_count,
                )
            if span is not None:
                span.set_attributes(
                    {
                        "embedding.model_revision": response.model_revision,
                        "embedding.dimension": response.dimension,
                        "embedding.latency_ms": response.latency_ms,
                        "embedding.attempt_count": response.attempt_count,
                        "embedding.cost_status": "unknown",
                    }
                )
                if usage is not None:
                    span.set_attribute("embedding.input_tokens", usage.input_tokens)
            return response


class TracedRerankerProvider:
    def __init__(
        self,
        inner: IRerankerProvider,
        tracer: Tracer,
        clock: Clock,
        *,
        ledger: LlmCallLedger | None = None,
        provider_name: str = "siliconflow",
    ) -> None:
        self._inner = inner
        self._tracer = tracer
        self._clock = clock
        self._ledger = ledger
        self._provider_name = provider_name

    @property
    def model_id(self) -> str:
        return self._inner.model_id

    async def rerank(self, request: RerankRequest) -> RerankResponse:
        if not request.documents:
            return await self._inner.rerank(request)

        model = request.model or self.model_id
        started: datetime = self._clock.now()
        with self._tracer.span(
            "rerank.rerank",
            {
                "model.provider": self._provider_name,
                "model.name": model,
                "rerank.document_count": len(request.documents),
                "model.cost_status": "unknown",
            },
        ) as span:
            call_id = (
                await self._ledger.start(
                    purpose="rerank",
                    provider=self._provider_name,
                    model=model,
                    now=started,
                    trace_id=self._tracer.trace_id,
                )
                if self._ledger is not None
                else None
            )
            try:
                results = await self._inner.rerank(request)
            except BaseException as error:
                attempt_count = error.attempt_count if isinstance(error, RerankCallError) else None
                if self._ledger is not None and call_id is not None:
                    await self._ledger.finish(
                        call_id,
                        now=self._clock.now(),
                        error=error,
                        attempt_count=attempt_count,
                    )
                if span is not None and attempt_count is not None:
                    span.set_attribute("rerank.attempt_count", attempt_count)
                raise

            if self._ledger is not None and call_id is not None:
                await self._ledger.finish(
                    call_id,
                    now=self._clock.now(),
                    response_model=self.model_id,
                    success=True,
                    attempt_count=results.attempt_count,
                )
            if span is not None:
                span.set_attributes(
                    {
                        "rerank.result_count": len(results.hits),
                        "rerank.attempt_count": results.attempt_count,
                        "rerank.cost_status": "unknown",
                    }
                )
            return results
