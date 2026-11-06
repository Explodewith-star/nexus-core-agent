"""Content-free durable accounting; a started call without a result is unknown."""

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import structlog
from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, Integer, Text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from nexus.shared.application.llm import LlmCallError, LlmResponse, LlmUsage
from nexus.shared.application.pricing import ModelPricing
from nexus.shared.infra.db import Base
from nexus.shared.infra.tracing import current_trace_attributes


class LlmCallRow(Base):
    __tablename__ = "llm_calls"

    call_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str | None] = mapped_column(Text)
    conversation_id: Mapped[str | None] = mapped_column(Text)
    message_id: Mapped[str | None] = mapped_column(Text)
    trace_id: Mapped[str | None] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    requested_model: Mapped[str] = mapped_column(Text, nullable=False)
    response_model: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    attempt_count: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    cached_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_nano_usd: Mapped[int | None] = mapped_column(BigInteger)
    price_cache_hit: Mapped[int | None] = mapped_column(BigInteger)
    price_cache_miss: Mapped[int | None] = mapped_column(BigInteger)
    price_output: Mapped[int | None] = mapped_column(BigInteger)
    error_type: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint(
            "status IN ('started', 'succeeded', 'failed', 'cancelled')", name="ck_llm_call_status"
        ),
        Index("ix_llm_calls_scope", "tenant_id", "conversation_id", "started_at"),
        Index("ix_llm_calls_message", "tenant_id", "message_id"),
    )


class SqlLlmCallLedger:
    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self._factory = factory

    async def start(
        self, *, purpose: str, provider: str, model: str, now: datetime, trace_id: str | None
    ) -> str:
        attributes = current_trace_attributes()
        call_id = uuid4().hex

        def link(name: str) -> str | None:
            value = attributes.get(name)
            return value if isinstance(value, str) and value else None

        async with self._factory() as session:
            session.add(
                LlmCallRow(
                    call_id=call_id,
                    tenant_id=link("tenant_id"),
                    conversation_id=link("conversation_id"),
                    message_id=link("message_id"),
                    trace_id=trace_id,
                    purpose=purpose,
                    provider=provider,
                    requested_model=model,
                    status="started",
                    started_at=now,
                )
            )
            await session.commit()
        return call_id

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
        if attempt_count is None:
            attempt_count = (
                response.attempt_count
                if response is not None
                else error.attempt_count
                if isinstance(error, LlmCallError)
                else None
            )
        if attempt_count is not None and attempt_count < 0:
            raise ValueError("attempt_count 不能为负")
        try:
            async with self._factory() as session:
                row = await session.get(LlmCallRow, call_id)
                if row is None:
                    raise ValueError("Missing durable LLM call")
                row.finished_at = now
                row.attempt_count = attempt_count
                row.status = "succeeded" if response is not None or success else "failed"
                if error is not None:
                    row.error_type = type(error).__name__
                    if row.error_type == "CancelledError":
                        row.status = "cancelled"
                if response is not None:
                    row.response_model = response.model
                    usage = response.usage
                elif response_model is not None:
                    row.response_model = response_model
                if usage is not None:
                    row.input_tokens = usage.input_tokens
                    row.cached_tokens = usage.cached_tokens
                    row.output_tokens = usage.output_tokens
                    if pricing is not None:
                        cached = min(usage.cached_tokens, usage.input_tokens)
                        # Nanodollars retain three extra decimals, rounded once at reporting.
                        numerator = (
                            cached * pricing.cache_hit_micro_usd_per_mtok
                            + max(0, usage.input_tokens - cached)
                            * pricing.cache_miss_micro_usd_per_mtok
                            + usage.output_tokens * pricing.output_micro_usd_per_mtok
                        )
                        row.cost_nano_usd = (numerator + 500) // 1000
                        row.price_cache_hit = pricing.cache_hit_micro_usd_per_mtok
                        row.price_cache_miss = pricing.cache_miss_micro_usd_per_mtok
                        row.price_output = pricing.output_micro_usd_per_mtok
                await session.commit()
        except SQLAlchemyError as error:
            # Do not throw away a paid response and cause regeneration. The committed
            # started row remains explicitly unknown for reconciliation.
            structlog.get_logger(__name__).error(
                "llm.ledger_finish_failed", call_id=call_id, error_type=type(error).__name__
            )
