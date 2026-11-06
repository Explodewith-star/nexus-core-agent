from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from structlog.testing import capture_logs

from nexus.shared.application.llm import (
    LlmCallError,
    LlmMessage,
    LlmRequest,
    LlmResponse,
    LlmRole,
    LlmUsage,
)
from nexus.shared.application.pricing import DEEPSEEK_FLASH
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.infra.llm_tracing import TracedLlmProvider, cost_of
from nexus.shared.infra.tracing import InMemoryTracer, LoggingTracer, NoopTracer, configure_tracing

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)  # 北京 20:00，低谷
PEAK_NOW = datetime(2026, 10, 30, 2, 0, tzinfo=UTC)  # 北京 10:00，高峰


class FixedClock:
    def __init__(self, moment: datetime = NOW) -> None:
        self._moment = moment

    def now(self) -> datetime:
        return self._moment


class FakeLlm:
    def __init__(self, outcome: LlmResponse | Exception) -> None:
        self._outcome = outcome

    async def complete(self, request: LlmRequest) -> LlmResponse:
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


class FakeLedger:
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
                "trace_id": trace_id,
                "now": now,
            }
        )
        return "call-1"

    async def finish(
        self,
        call_id: str,
        *,
        now: datetime,
        response: LlmResponse | None = None,
        pricing: object | None = None,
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


def request() -> LlmRequest:
    return LlmRequest(
        model="deepseek-flash",
        messages=(LlmMessage(role=LlmRole.USER, content="hi"),),
        json_mode=True,
    )


def response(
    *, cached: int = 800, input_tokens: int = 1000, output: int = 100, attempts: int = 1
) -> LlmResponse:
    return LlmResponse(
        text="ok",
        model="deepseek-flash",
        usage=LlmUsage(input_tokens=input_tokens, cached_tokens=cached, output_tokens=output),
        latency_ms=42,
        attempt_count=attempts,
    )


# --------------------------------------------------------------------- span


async def test_creates_llm_span_with_economy_attributes() -> None:
    tracer = InMemoryTracer()
    provider = TracedLlmProvider(FakeLlm(response()), tracer, FixedClock())

    await provider.complete(request())

    spans = tracer.named("llm.complete")
    assert len(spans) == 1
    span = spans[0]
    assert span.attributes["llm.model"] == "deepseek-flash"
    assert span.attributes["llm.input_tokens"] == 1000
    assert span.attributes["llm.cached_tokens"] == 800
    assert span.attributes["llm.output_tokens"] == 100
    assert span.attributes["llm.cache_hit_ratio"] == pytest.approx(0.8)
    assert span.attributes["llm.peak"] is False
    assert span.status == "ok"


async def test_cost_is_recorded_in_span() -> None:
    tracer = InMemoryTracer()
    provider = TracedLlmProvider(FakeLlm(response()), tracer, FixedClock())

    await provider.complete(request())

    expected = DEEPSEEK_FLASH.cost_micro_usd(response().usage)
    assert tracer.named("llm.complete")[0].attributes["llm.cost_micro_usd"] == expected


async def test_usage_event_is_added() -> None:
    tracer = InMemoryTracer()
    provider = TracedLlmProvider(FakeLlm(response()), tracer, FixedClock())

    await provider.complete(request())

    events = tracer.named("llm.complete")[0].events
    assert [name for name, _ in events] == ["usage"]


async def test_peak_flag_and_double_cost() -> None:
    tracer = InMemoryTracer()
    provider = TracedLlmProvider(FakeLlm(response()), tracer, FixedClock(PEAK_NOW))

    await provider.complete(request())

    span = tracer.named("llm.complete")[0]
    assert span.attributes["llm.peak"] is True
    base = DEEPSEEK_FLASH.cost_micro_usd(response().usage)
    # 高峰价是低谷价的 2 倍；两次独立舍入可能产生 1 微美元的差异
    assert span.attributes["llm.cost_micro_usd"] == pytest.approx(base * 2, abs=1)


async def test_last_usage_is_exposed() -> None:
    provider = TracedLlmProvider(FakeLlm(response()), InMemoryTracer(), FixedClock())

    await provider.complete(request())

    assert provider.last_usage is not None
    assert provider.last_usage.model == "deepseek-flash"
    assert provider.last_usage.cache_hit_ratio == pytest.approx(0.8)
    assert provider.last_usage.peak is False


async def test_attempt_count_is_recorded_on_the_logical_call() -> None:
    tracer = InMemoryTracer()
    ledger = FakeLedger()
    provider = TracedLlmProvider(FakeLlm(response(attempts=3)), tracer, FixedClock(), ledger=ledger)

    await provider.complete(request())

    assert tracer.named("llm.complete")[0].attributes["llm.attempt_count"] == 3
    assert ledger.finished[0]["attempt_count"] == 3


async def test_failed_attempt_count_is_recorded_without_error_text() -> None:
    error = LlmCallError("synthetic transport error", retryable=True, attempt_count=2)
    tracer = InMemoryTracer()
    ledger = FakeLedger()
    provider = TracedLlmProvider(FakeLlm(error), tracer, FixedClock(), ledger=ledger)

    with pytest.raises(LlmCallError):
        await provider.complete(request())

    assert tracer.named("llm.complete")[0].attributes["llm.attempt_count"] == 2
    assert ledger.finished[0]["attempt_count"] == 2
    assert type(ledger.finished[0]["error"]).__name__ == "LlmCallError"


async def test_unknown_attempt_count_stays_unknown_on_generic_failure() -> None:
    tracer = InMemoryTracer()
    ledger = FakeLedger()
    provider = TracedLlmProvider(
        FakeLlm(TimeoutError("synthetic")), tracer, FixedClock(), ledger=ledger
    )

    with pytest.raises(TimeoutError):
        await provider.complete(request())

    assert "llm.attempt_count" not in tracer.named("llm.complete")[0].attributes
    assert ledger.finished[0]["attempt_count"] is None


async def test_unknown_response_model_cost_is_unknown_not_free() -> None:
    tracer = InMemoryTracer()
    provider = TracedLlmProvider(
        FakeLlm(replace(response(), model="unpriced")), tracer, FixedClock()
    )
    await provider.complete(request())
    span = tracer.named("llm.complete")[0]
    assert span.attributes["llm.cost_status"] == "unknown"
    assert "llm.cost_micro_usd" not in span.attributes
    assert provider.last_usage is not None and provider.last_usage.cost_micro_usd is None


async def test_empty_custom_price_table_does_not_use_default_prices() -> None:
    tracer = InMemoryTracer()
    provider = TracedLlmProvider(FakeLlm(response()), tracer, FixedClock(), pricing_table={})
    await provider.complete(request())
    assert tracer.named("llm.complete")[0].attributes["llm.cost_status"] == "unknown"


async def test_purpose_separates_generation_from_verification_calls() -> None:
    tracer = InMemoryTracer()
    for purpose in ("reply_generation", "claim_verification"):
        await TracedLlmProvider(
            FakeLlm(response()), tracer, FixedClock(), purpose=purpose
        ).complete(request())
    spans = tracer.named("llm.complete")
    assert [span.attributes["llm.purpose"] for span in spans] == [
        "reply_generation",
        "claim_verification",
    ]
    assert sum(int(span.attributes["llm.cost_micro_usd"]) for span in spans) == (
        2 * DEEPSEEK_FLASH.cost_micro_usd(response().usage)
    )


async def test_production_model_spans_do_not_log_prompt_or_response() -> None:
    tracer = LoggingTracer(FixedClock())
    provider = TracedLlmProvider(
        FakeLlm(replace(response(), text="private response")),
        tracer,
        FixedClock(),
        purpose="reply_generation",
    )
    private_request = replace(
        request(),
        messages=(LlmMessage(role=LlmRole.USER, content="private prompt"),),
    )
    with capture_logs() as logs, tracer.span("turn", {"message_id": "m1"}):
        await provider.complete(private_request)
    calls = [
        row
        for row in logs
        if row["event"] == "span.finished" and row["span_name"] == "llm.complete"
    ]
    assert len(calls) == 1
    assert calls[0]["attributes"]["message_id"] == "m1"
    assert calls[0]["attributes"]["llm.purpose"] == "reply_generation"
    assert "private prompt" not in repr(logs)
    assert "private response" not in repr(logs)


async def test_failed_attempt_clears_previous_usage() -> None:
    class Flaky:
        calls = 0

        async def complete(self, request: LlmRequest) -> LlmResponse:
            self.calls += 1
            if self.calls == 2:
                raise LlmCallError("unavailable", retryable=True)
            return response()

    tracer = InMemoryTracer()
    provider = TracedLlmProvider(Flaky(), tracer, FixedClock())
    await provider.complete(request())
    with pytest.raises(LlmCallError):
        await provider.complete(request())
    assert provider.last_usage is None
    assert tracer.named("llm.complete")[1].attributes["llm.cost_status"] == "unknown"


async def test_durable_ledger_records_success_path() -> None:
    ledger = FakeLedger()
    provider = TracedLlmProvider(
        FakeLlm(response()),
        InMemoryTracer(),
        FixedClock(),
        purpose="reply_generation",
        ledger=ledger,
    )
    await provider.complete(request())
    assert ledger.started and ledger.finished
    assert ledger.finished[0]["response"] is not None
    assert ledger.finished[0]["error"] is None


async def test_durable_ledger_records_failure_path() -> None:
    ledger = FakeLedger()
    original = LlmCallError("boom", retryable=True)
    provider = TracedLlmProvider(FakeLlm(original), InMemoryTracer(), FixedClock(), ledger=ledger)
    with pytest.raises(LlmCallError):
        await provider.complete(request())
    assert ledger.started and ledger.finished
    assert ledger.finished[0]["response"] is None
    assert ledger.finished[0]["error"] is original


# --------------------------------------------------------------------- 错误语义


async def test_error_is_recorded_and_reraised_unchanged() -> None:
    tracer = InMemoryTracer()
    original = LlmCallError("boom", retryable=True)
    provider = TracedLlmProvider(FakeLlm(original), tracer, FixedClock())

    with pytest.raises(LlmCallError) as captured:
        await provider.complete(request())

    assert captured.value is original
    span = tracer.named("llm.complete")[0]
    assert span.status == "error"
    assert span.errors == [original]


async def test_tracing_does_not_alter_response() -> None:
    original = response()

    result = await TracedLlmProvider(FakeLlm(original), InMemoryTracer(), FixedClock()).complete(
        request()
    )

    assert result is original


# --------------------------------------------------------------------- Noop


async def test_noop_tracer_works_without_configuration() -> None:
    provider = TracedLlmProvider(FakeLlm(response()), NoopTracer(), FixedClock())

    result = await provider.complete(request())

    assert result.text == "ok"


def test_configure_tracing_degrades_when_sdk_missing() -> None:
    """未安装 OTel SDK 时必须返回 NoopTracer，而不是抛异常。"""
    tracer = configure_tracing(service_name="nexus-test")

    assert tracer is not None
    assert hasattr(tracer, "span")


# --------------------------------------------------------------------- 批量回算


def test_cost_of_helper_matches_provider() -> None:
    assert cost_of(response(), model="deepseek-flash", moment=NOW) == (
        DEEPSEEK_FLASH.cost_micro_usd(response().usage)
    )


def test_cost_of_handles_unknown_model() -> None:
    assert cost_of(response(), model="nope") == 0


def test_invalid_requests_are_rejected_by_pricing() -> None:
    from nexus.shared.application.pricing import ModelPricing

    with pytest.raises(InvalidValueError):
        ModelPricing(
            model="",
            cache_hit_micro_usd_per_mtok=0,
            cache_miss_micro_usd_per_mtok=0,
            output_micro_usd_per_mtok=0,
        )
