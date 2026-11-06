"""Conservative, non-refunding budget guard for paid synthetic evaluations."""

from __future__ import annotations

from nexus.shared.application.llm import (
    LlmCallError,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    LlmUsage,
)
from nexus.shared.application.pricing import DEFAULT_PRICING


class EvaluationBudget:
    def __init__(self, *, micro_usd: int, transport_attempts: int = 3) -> None:
        if micro_usd <= 0 or transport_attempts <= 0:
            raise ValueError("Evaluation budget and attempts must be positive")
        self.limit = micro_usd
        self.transport_attempts = transport_attempts
        self.reserved = 0
        self.calls = 0

    def reserve(self, request: LlmRequest) -> None:
        base = DEFAULT_PRICING.get(request.model)
        if (
            base is None
            or request.max_output_tokens is None
            or request.max_output_tokens <= 0
            or any(message.images for message in request.messages)
        ):
            raise LlmCallError(
                "Evaluation requires a priced, bounded text request", retryable=False
            )
        # DeepSeek's byte tokenizer cannot use more content tokens than UTF-8 bytes.
        # Reserve framing, peak/no-cache rates and all transport attempts; never refund.
        size = sum(len(message.content.encode("utf-8")) + 256 for message in request.messages)
        cost = base.peak().cost_micro_usd(
            LlmUsage(input_tokens=size + 1024, output_tokens=request.max_output_tokens)
        )
        reservation = (cost + 1) * self.transport_attempts
        if self.reserved + reservation > self.limit:
            raise LlmCallError("Synthetic evaluation budget exhausted", retryable=False)
        self.reserved += reservation
        self.calls += 1


class BudgetedEvaluationProvider:
    def __init__(self, inner: LlmProvider, budget: EvaluationBudget) -> None:
        self._inner = inner
        self._budget = budget

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self._budget.reserve(request)
        return await self._inner.complete(request)
