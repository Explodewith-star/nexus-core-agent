"""Durable LLM accounting against a disposable PostgreSQL container."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import Table, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.core.container import DockerContainer
from testcontainers.core.waiting_utils import wait_for_logs

from nexus.shared.application.embedding import (
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingUsage,
)
from nexus.shared.application.llm import LlmCallError, LlmResponse, LlmUsage
from nexus.shared.application.pricing import ModelPricing
from nexus.shared.application.rerank import (
    RerankDocument,
    RerankHit,
    RerankRequest,
    RerankResponse,
)
from nexus.shared.infra.db import Base
from nexus.shared.infra.llm_call_ledger import LlmCallRow, SqlLlmCallLedger
from nexus.shared.infra.model_call_tracing import (
    TracedEmbeddingProvider,
    TracedRerankerProvider,
)
from nexus.shared.infra.tracing import NoopTracer

pytestmark = pytest.mark.integration
NOW = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def ledger_database_url() -> Iterator[str]:
    container = (
        DockerContainer("pgvector/pgvector:pg17")
        .with_env("POSTGRES_USER", "ledger_test")
        .with_env("POSTGRES_PASSWORD", "isolated_test_only")
        .with_env("POSTGRES_DB", "ledger_test")
        .with_exposed_ports(5432)
    )
    with container:
        wait_for_logs(container, "database system is ready to accept connections", timeout=60)
        yield (
            f"postgresql+asyncpg://ledger_test:isolated_test_only@"
            f"{container.get_container_host_ip()}:{container.get_exposed_port(5432)}/ledger_test"
        )


@pytest.fixture
async def ledger(
    ledger_database_url: str,
) -> AsyncIterator[tuple[SqlLlmCallLedger, async_sessionmaker[AsyncSession]]]:
    schema = f"ledger_{uuid4().hex}"
    admin = create_async_engine(ledger_database_url)
    async with admin.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        ledger_database_url,
        connect_args={"server_settings": {"search_path": schema}},
    )
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(sync, tables=[cast(Table, LlmCallRow.__table__)])
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield SqlLlmCallLedger(factory), factory
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def test_call_ledger_records_success_failure_and_unknown_cost(
    ledger: tuple[SqlLlmCallLedger, async_sessionmaker[AsyncSession]],
) -> None:
    repository, factory = ledger
    success_id = await repository.start(
        purpose="reply_generation",
        provider="deepseek",
        model="requested-model",
        now=NOW,
        trace_id="trace-1",
    )
    async with factory() as session:
        started = await session.get(LlmCallRow, success_id)
    assert started is not None
    assert started.status == "started" and started.attempt_count is None
    pricing = ModelPricing(
        model="priced-model",
        cache_hit_micro_usd_per_mtok=3_000,
        cache_miss_micro_usd_per_mtok=150_000,
        output_micro_usd_per_mtok=600_000,
    )
    response = LlmResponse(
        text="sensitive response that must not be stored",
        model="priced-model",
        usage=LlmUsage(input_tokens=1_000, cached_tokens=800, output_tokens=100),
        attempt_count=2,
    )
    await repository.finish(
        success_id,
        now=NOW + timedelta(seconds=2),
        response=response,
        pricing=pricing,
    )

    failed_id = await repository.start(
        purpose="memory_extraction",
        provider="deepseek",
        model="unpriced-model",
        now=NOW,
        trace_id=None,
    )
    await repository.finish(
        failed_id,
        now=NOW + timedelta(seconds=3),
        error=LlmCallError("do not persist error text", retryable=True, attempt_count=3),
    )

    unknown_id = await repository.start(
        purpose="claim_verification",
        provider="deepseek",
        model="unpriced-model",
        now=NOW,
        trace_id=None,
    )
    await repository.finish(
        unknown_id,
        now=NOW + timedelta(seconds=4),
        response=LlmResponse(
            text="unpriced response",
            model="unpriced-model",
            usage=LlmUsage(input_tokens=10, output_tokens=5),
        ),
    )
    uncounted_failure_id = await repository.start(
        purpose="reply_generation",
        provider="custom",
        model="unpriced-model",
        now=NOW,
        trace_id=None,
    )
    await repository.finish(
        uncounted_failure_id,
        now=NOW + timedelta(seconds=5),
        error=TimeoutError("attempt count not available"),
    )

    async with factory() as session:
        rows = {
            row.call_id: row
            for row in (
                await session.scalars(
                    select(LlmCallRow).where(
                        LlmCallRow.call_id.in_(
                            [success_id, failed_id, unknown_id, uncounted_failure_id]
                        )
                    )
                )
            ).all()
        }

    success = rows[success_id]
    assert success.status == "succeeded"
    assert success.requested_model == "requested-model"
    assert success.response_model == "priced-model"
    assert success.cost_nano_usd == 92_400
    assert success.attempt_count == 2
    assert success.trace_id == "trace-1"
    failed = rows[failed_id]
    assert failed.status == "failed"
    assert failed.error_type == "LlmCallError"
    assert failed.attempt_count == 3
    assert failed.cost_nano_usd is None
    unknown = rows[unknown_id]
    assert unknown.status == "succeeded"
    assert unknown.cost_nano_usd is None
    assert unknown.attempt_count == 1
    assert rows[uncounted_failure_id].attempt_count is None
    assert set(LlmCallRow.__table__.columns.keys()).isdisjoint(
        {"prompt", "response", "content", "error_message"}
    )


async def test_embedding_and_rerank_calls_are_durable_but_unpriced(
    ledger: tuple[SqlLlmCallLedger, async_sessionmaker[AsyncSession]],
) -> None:
    repository, factory = ledger

    class Embedding:
        model_id = "embedding-model"
        model_revision = "r1"
        dimension = 2

        async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
            return EmbeddingResponse(
                vectors=((0.1, 0.2),),
                model_id=self.model_id,
                model_revision=self.model_revision,
                dimension=self.dimension,
                usage=EmbeddingUsage(input_tokens=42),
            )

    class Reranker:
        model_id = "rerank-model"

        async def rerank(self, request: RerankRequest) -> RerankResponse:
            return RerankResponse(
                hits=(RerankHit(doc_id=request.documents[0].doc_id, score=0.8),),
                attempt_count=2,
            )

    class Clock:
        def now(self) -> datetime:
            return NOW

    await TracedEmbeddingProvider(Embedding(), NoopTracer(), Clock(), ledger=repository).embed(
        EmbeddingRequest(inputs=("synthetic text",))
    )
    await TracedRerankerProvider(Reranker(), NoopTracer(), Clock(), ledger=repository).rerank(
        RerankRequest(
            query="synthetic query",
            documents=(RerankDocument(doc_id="m1", text="synthetic document"),),
        )
    )

    async with factory() as session:
        rows = (await session.scalars(select(LlmCallRow).order_by(LlmCallRow.purpose))).all()

    assert [row.purpose for row in rows] == ["embedding", "rerank"]
    assert rows[0].status == rows[1].status == "succeeded"
    assert rows[0].input_tokens == 42
    assert rows[0].cost_nano_usd is None and rows[1].cost_nano_usd is None
    assert rows[1].input_tokens is None
    assert rows[0].attempt_count == 1 and rows[1].attempt_count == 2
    assert all(not row.error_type for row in rows)
