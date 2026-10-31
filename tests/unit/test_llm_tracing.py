from __future__ import annotations

from datetime import UTC, datetime

import pytest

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
from nexus.shared.infra.tracing import InMemoryTracer, NoopTracer, configure_tracing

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


def request() -> LlmRequest:
    return LlmRequest(
        model="deepseek-flash",
        messages=(LlmMessage(role=LlmRole.USER, content="hi"),),
        json_mode=True,
    )


def response(*, cached: int = 800, input_tokens: int = 1000, output: int = 100) -> LlmResponse:
    return LlmResponse(
        text="ok",
        model="deepseek-flash",
        usage=LlmUsage(input_tokens=input_tokens, cached_tokens=cached, output_tokens=output),
        latency_ms=42,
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
