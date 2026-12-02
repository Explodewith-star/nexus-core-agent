"""月度成本闸的单元测试。

预算没有后果就只是装饰，所以这里重点验证"它真的会拦住花钱"，以及
三个不该误伤的边界：未配置（0）、查不到成本（DB 抖动）、以及间隔内的重复判断。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast

from nexus.modules.conversation.application.auto_reply import (
    AutoReplyConfig,
    AutoReplyWorker,
    MonthlyBudgetExceeded,
)
from nexus.modules.conversation.application.produce_response import ProduceResponseHandler

NOW = datetime(2026, 10, 31, 22, 0, tzinfo=UTC)


class FixedClock:
    def __init__(self, now: datetime = NOW) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=seconds)


class Spent:
    def __init__(self, value: int = 0) -> None:
        self.value = value
        self.calls = 0
        self.error: Exception | None = None

    async def __call__(self) -> int:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.value


def guard(spent: Spent, *, limit: int = 1000, interval: float = 300.0) -> MonthlyBudgetExceeded:
    return MonthlyBudgetExceeded(
        spent,
        limit_micro_usd=limit,
        interval_seconds=interval,
        clock=FixedClock(),
    )


async def test_disabled_budget_always_allows_and_never_queries() -> None:
    spent = Spent(10_000)

    assert await guard(spent, limit=0).allows() is True
    assert spent.calls == 0


async def test_under_budget_allows() -> None:
    spent = Spent(900)
    gate = guard(spent, limit=1000)

    assert await gate.allows() is True
    assert spent.calls == 1


async def test_over_budget_blocks() -> None:
    gate = guard(Spent(1000), limit=1000)

    assert await gate.allows() is False


async def test_exactly_at_limit_blocks() -> None:
    """边界取 >=：到上限就该停，不能等到超了才停。"""
    gate = guard(Spent(1000), limit=1000)

    assert await gate.allows() is False


async def test_check_is_rate_limited() -> None:
    """每条消息都跑一次月度 SUM 等于给每次回复加一次聚合查询。"""
    spent = Spent(900)
    gate = guard(spent, limit=1000, interval=300)

    assert await gate.allows() is True
    assert await gate.allows() is True
    assert spent.calls == 1


async def test_verdict_is_refreshed_after_interval() -> None:
    clock = FixedClock()
    spent = Spent(0)
    gate = MonthlyBudgetExceeded(
        spent,
        limit_micro_usd=1000,
        interval_seconds=300,
        clock=clock,
    )

    assert await gate.allows() is True
    spent.value = 5000
    clock.advance(301)
    assert await gate.allows() is False
    assert spent.calls == 2


async def test_lookup_failure_does_not_stop_replies() -> None:
    """查不到成本只该少一层保护，不该让 Agent 停摆。"""
    spent = Spent()
    spent.error = RuntimeError("db down")
    gate = guard(spent)

    assert await gate.allows() is True


class StubSource:
    def __init__(self) -> None:
        self.calls = 0

    async def find_pending(self, *, since, exclude_sender, limit):  # type: ignore[no-untyped-def]
        self.calls += 1
        return ()

    async def find_open_threads(self, *, since, limit):  # type: ignore[no-untyped-def]
        # 主动接话头默认关闭，这条路径在预算用例里不该被走到。
        raise AssertionError("预算用例不该触发主动接话")


class StubHistory:
    async def recent_reply_turns(self, **kwargs):  # type: ignore[no-untyped-def]
        return ()

    async def recent_messages(self, *, conversation_id, cursor, limit, include_ids=()):  # type: ignore[no-untyped-def]
        return ()

    async def recent_speakers(self, *, conversation_id, since, limit):  # type: ignore[no-untyped-def]
        # 真 @ 的候选来源；这些用例不关心 @，返回空即可。
        return ()


class StubProduce:
    def __init__(self) -> None:
        self.commands: list[object] = []

    async def handle(self, command):  # type: ignore[no-untyped-def]
        self.commands.append(command)
        return None

    async def abandon(self, command, *, reason_code):  # type: ignore[no-untyped-def]
        return None


async def test_worker_allows_non_model_admin_commands_when_over_budget() -> None:
    """预算耗尽仍扫描命令，但不调用生成器，确保精确管理操作可用。"""
    source = StubSource()
    produce = StubProduce()
    worker = AutoReplyWorker(
        source=source,
        history=StubHistory(),
        produce=cast(ProduceResponseHandler, produce),
        clock=FixedClock(),
        config=AutoReplyConfig(agent_channel_user_id="wxid_self", think_delay_seconds=(0.0, 0.0)),
        budget=guard(Spent(5000), limit=1000),
    )

    tick = await worker.run_once()

    assert tick.error == "budget_exhausted"
    assert source.calls == 1
    assert produce.commands == []


async def test_worker_scans_normally_when_budget_is_fine() -> None:
    source = StubSource()
    worker = AutoReplyWorker(
        source=source,
        history=StubHistory(),
        produce=cast(ProduceResponseHandler, StubProduce()),
        clock=FixedClock(),
        config=AutoReplyConfig(agent_channel_user_id="wxid_self", think_delay_seconds=(0.0, 0.0)),
        budget=guard(Spent(0), limit=1000),
    )

    tick = await worker.run_once()

    assert tick.error is None
    assert source.calls == 1
