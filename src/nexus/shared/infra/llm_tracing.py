"""给 LLM 调用加追踪与成本核算。

用装饰器方式包一层，**业务代码零改动**：

```python
provider = TracedLlmProvider(DeepSeekProvider(key), tracer, clock)
```

每个调用产生一个 ``llm.complete`` span，带：

```text
llm.provider / llm.model / llm.messages / llm.json_mode / llm.peak
llm.input_tokens / llm.cached_tokens / llm.output_tokens
llm.cache_hit_ratio / llm.latency_ms / llm.cost_micro_usd / llm.finish_reason
llm.purpose / llm.cost_status / llm.response_model
```

未知模型价格或失败时不生成零费用，单次span保留unknown；业务总账仍沿用原有口径。
失败时 span 记录异常后原样抛出——**追踪层不改变错误语义**。

DeepSeek 传输重试由底层适配器另记 ``llm.provider_attempt`` 子 span；
``llm_calls`` 账本仍按一次逻辑调用计费，不把未知的失败尝试伪算成零成本。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from nexus.shared.application.clock import Clock
from nexus.shared.application.llm import (
    LlmCallError,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    LlmUsage,
)
from nexus.shared.application.pricing import (
    DEFAULT_PRICING,
    ModelPricing,
    is_peak_hour,
    pricing_for,
)
from nexus.shared.application.tracing import Tracer


class LlmCallLedger(Protocol):
    async def start(
        self, *, purpose: str, provider: str, model: str, now: datetime, trace_id: str | None
    ) -> str: ...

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
    ) -> None: ...


@dataclass(frozen=True, kw_only=True)
class TracedUsage:
    """单次调用后的经济指标，便于外部汇总。"""

    model: str
    cost_micro_usd: int | None
    cache_hit_ratio: float
    peak: bool


class TracedLlmProvider:
    """透明代理：行为与内层一致，额外产生 span 与成本。"""

    def __init__(
        self,
        inner: LlmProvider,
        tracer: Tracer,
        clock: Clock,
        *,
        pricing_table: dict[str, ModelPricing] | None = None,
        provider_name: str = "deepseek",
        purpose: str = "unspecified",
        ledger: LlmCallLedger | None = None,
    ) -> None:
        self._inner = inner
        self._tracer = tracer
        self._clock = clock
        self._pricing_table = pricing_table
        self._provider_name = provider_name
        self._purpose = purpose
        self._ledger = ledger
        self.last_usage: TracedUsage | None = None

    async def complete(self, request: LlmRequest) -> LlmResponse:
        now = self._clock.now()
        peak = is_peak_hour(now)
        self.last_usage = None

        with self._tracer.span(
            "llm.complete",
            {
                "llm.provider": self._provider_name,
                "llm.model": request.model,
                "llm.messages": len(request.messages),
                "llm.json_mode": request.json_mode,
                "llm.peak": peak,
                "llm.purpose": self._purpose,
                "llm.cost_status": "unknown",
            },
        ) as span:
            call_id = (
                await self._ledger.start(
                    purpose=self._purpose,
                    provider=self._provider_name,
                    model=request.model,
                    now=now,
                    trace_id=self._tracer.trace_id,
                )
                if self._ledger is not None
                else None
            )
            try:
                response = await self._inner.complete(request)
            except BaseException as error:
                attempt_count = error.attempt_count if isinstance(error, LlmCallError) else None
                if self._ledger is not None and call_id is not None:
                    await self._ledger.finish(
                        call_id,
                        now=self._clock.now(),
                        error=error,
                        attempt_count=attempt_count,
                    )
                if span is not None and attempt_count is not None:
                    span.set_attribute("llm.attempt_count", attempt_count)
                raise
            attempt_count = response.attempt_count

            table = DEFAULT_PRICING if self._pricing_table is None else self._pricing_table
            base = table.get(response.model)
            pricing = (base.peak() if peak else base) if base is not None else None
            cost = pricing.cost_micro_usd(response.usage) if pricing is not None else None
            if self._ledger is not None and call_id is not None:
                await self._ledger.finish(
                    call_id,
                    now=self._clock.now(),
                    response=response,
                    pricing=pricing,
                    attempt_count=attempt_count,
                )
            ratio = response.usage.cache_hit_ratio
            span.set_attributes(
                {
                    "llm.input_tokens": response.usage.input_tokens,
                    "llm.cached_tokens": response.usage.cached_tokens,
                    "llm.output_tokens": response.usage.output_tokens,
                    "llm.cache_hit_ratio": round(ratio, 4),
                    "llm.latency_ms": response.latency_ms,
                    "llm.response_model": response.model,
                    "llm.cost_status": "known" if cost is not None else "unknown",
                    "llm.finish_reason": response.finish_reason or "",
                    "llm.attempt_count": attempt_count,
                }
            )
            if cost is not None:
                span.set_attribute("llm.cost_micro_usd", cost)
                span.add_event("usage", {"cost_micro_usd": cost})
            else:
                span.add_event("usage", {"cost_status": "unknown"})
            if pricing is not None:
                span.set_attributes(
                    {
                        "llm.price_cache_hit_per_mtok": pricing.cache_hit_micro_usd_per_mtok,
                        "llm.price_cache_miss_per_mtok": pricing.cache_miss_micro_usd_per_mtok,
                        "llm.price_output_per_mtok": pricing.output_micro_usd_per_mtok,
                    }
                )

            self.last_usage = TracedUsage(
                model=response.model,
                cost_micro_usd=cost,
                cache_hit_ratio=ratio,
                peak=peak,
            )
            return response


def cost_of(
    response: LlmResponse,
    *,
    model: str,
    moment: datetime | None = None,
    table: dict[str, ModelPricing] | None = None,
) -> int:
    """不经追踪层也能算成本（用于批量回算历史数据）。"""
    return pricing_for(model, moment, table).cost_micro_usd(response.usage)
