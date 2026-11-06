from __future__ import annotations

from dataclasses import replace

import pytest

from nexus.shared.application.llm import LlmCallError, LlmMessage, LlmRequest, LlmRole
from nexus.shared.infra.eval_budget import EvaluationBudget


def request() -> LlmRequest:
    return LlmRequest(
        model="deepseek-flash",
        messages=(LlmMessage(role=LlmRole.USER, content="合成测试"),),
        max_output_tokens=256,
    )


def test_eval_budget_does_not_refund_and_stops_before_overrun() -> None:
    initial = EvaluationBudget(micro_usd=1_000_000)
    initial.reserve(request())
    cost = initial.reserved
    budget = EvaluationBudget(micro_usd=cost * 2)
    budget.reserve(request())
    budget.reserve(request())
    with pytest.raises(LlmCallError, match="exhausted"):
        budget.reserve(request())
    assert budget.reserved == cost * 2
    assert budget.calls == 2


@pytest.mark.parametrize(
    "bad",
    [replace(request(), model="unpriced"), replace(request(), max_output_tokens=None)],
)
def test_unbounded_or_unknown_price_request_is_not_sent(bad: LlmRequest) -> None:
    budget = EvaluationBudget(micro_usd=1_000_000)
    with pytest.raises(LlmCallError, match="priced"):
        budget.reserve(bad)
    assert budget.calls == 0
