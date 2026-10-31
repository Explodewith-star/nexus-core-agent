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
```

失败时 span 记录异常后原样抛出——**追踪层不改变错误语义**。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from nexus.shared.application.clock import Clock
from nexus.shared.application.llm import LlmProvider, LlmRequest, LlmResponse
from nexus.shared.application.pricing import ModelPricing, is_peak_hour, pricing_for
from nexus.shared.application.tracing import Tracer


@dataclass(frozen=True, kw_only=True)
class TracedUsage:
    """单次调用后的经济指标，便于外部汇总。"""

    model: str
    cost_micro_usd: int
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
    ) -> None:
        self._inner = inner
        self._tracer = tracer
        self._clock = clock
        self._pricing_table = pricing_table
        self._provider_name = provider_name
        self.last_usage: TracedUsage | None = None

    async def complete(self, request: LlmRequest) -> LlmResponse:
        now = self._clock.now()
        peak = is_peak_hour(now)
        base = pricing_for(request.model, None, self._pricing_table)
        pricing = base.peak() if peak else base

        with self._tracer.span(
            "llm.complete",
            {
                "llm.provider": self._provider_name,
                "llm.model": request.model,
                "llm.messages": len(request.messages),
                "llm.json_mode": request.json_mode,
                "llm.peak": peak,
            },
        ) as span:
            response = await self._inner.complete(request)

            cost = pricing.cost_micro_usd(response.usage)
            ratio = response.usage.cache_hit_ratio
            span.set_attributes(
                {
                    "llm.input_tokens": response.usage.input_tokens,
                    "llm.cached_tokens": response.usage.cached_tokens,
                    "llm.output_tokens": response.usage.output_tokens,
                    "llm.cache_hit_ratio": round(ratio, 4),
                    "llm.latency_ms": response.latency_ms,
                    "llm.cost_micro_usd": cost,
                    "llm.finish_reason": response.finish_reason or "",
                }
            )
            span.add_event("usage", {"cost_micro_usd": cost})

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
