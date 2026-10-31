"""发送配额策略单元测试。

重点在边界：刚好第 N 条、跨窗口重置、主动与被动互不挤占。
这些是纯函数最容易写错、也最容易在真实流量里才暴露的地方。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.domain.send_quota import (
    QuotaReason,
    SendKind,
    SendQuotaConfig,
    SendQuotaDecision,
    SendQuotaPolicy,
    SendRecord,
)
from nexus.shared.domain.errors import InvalidValueError

NOW = datetime(2026, 11, 1, 14, 0, tzinfo=UTC)


def record(minutes_ago: int, *, kind: SendKind = SendKind.PASSIVE) -> SendRecord:
    return SendRecord(
        conversation_id="c1",
        sent_at=NOW - timedelta(minutes=minutes_ago),
        kind=kind,
    )


def decide(
    records: list[SendRecord],
    *,
    kind: SendKind = SendKind.PASSIVE,
    config: SendQuotaConfig | None = None,
) -> SendQuotaDecision:
    return SendQuotaPolicy(config).decide(records, kind=kind, now=NOW)


# ------------------------------------------------------------------ 被动配额
def test_empty_ledger_allows() -> None:
    decision = decide([])

    assert decision.allowed is True
    assert decision.reason is QuotaReason.OK
    assert decision.used_hourly == 0


def test_third_send_in_an_hour_is_allowed_when_limit_is_three() -> None:
    """上限 3 = "一小时最多 3 条"。已经发了 2 条时，第 3 条应当放行。"""
    records = [record(50), record(30)]

    decision = decide(records)

    assert decision.allowed is True
    assert decision.used_hourly == 2


def test_fourth_send_within_an_hour_is_blocked() -> None:
    """已经发了 3 条，再发就变 4 条，超过上限。"""
    records = [record(50), record(30), record(5)]

    decision = decide(records)

    assert decision.allowed is False
    assert decision.reason is QuotaReason.HOURLY_LIMIT
    assert decision.used_hourly == 3


def test_messages_older_than_an_hour_do_not_count() -> None:
    """滚动窗口：61 分钟前的三条不占这个小时的额度。"""
    records = [record(61), record(90), record(120)]

    assert decide(records).allowed is True


def test_daily_limit_blocks_even_when_hourly_is_free() -> None:
    config = SendQuotaConfig(passive_hourly=10, passive_daily=3)
    records = [record(600), record(500), record(400)]

    decision = decide(records, config=config)

    assert decision.allowed is False
    assert decision.reason is QuotaReason.DAILY_LIMIT


def test_messages_older_than_a_day_do_not_count() -> None:
    config = SendQuotaConfig(passive_hourly=10, passive_daily=2)
    records = [record(60 * 25), record(60 * 30)]

    assert decide(records, config=config).allowed is True


def test_proactive_sends_count_against_the_hourly_cap() -> None:
    """一小时内总共能发几条，与"这条是谁挑起的"无关——风控看的是总量。"""
    records = [
        record(50, kind=SendKind.PROACTIVE),
        record(30, kind=SendKind.PROACTIVE),
        record(5, kind=SendKind.PROACTIVE),
    ]

    decision = decide(records, kind=SendKind.PASSIVE)

    assert decision.allowed is False
    assert decision.reason is QuotaReason.HOURLY_LIMIT


# ------------------------------------------------------------------ 主动配额
def test_proactive_is_blocked_after_one_per_day() -> None:
    records = [record(300, kind=SendKind.PROACTIVE)]

    decision = decide(records, kind=SendKind.PROACTIVE)

    assert decision.allowed is False
    assert decision.reason is QuotaReason.PROACTIVE_DAILY_LIMIT


def test_proactive_requires_a_gap_between_speaks() -> None:
    config = SendQuotaConfig(proactive_daily=5, proactive_min_gap_minutes=120)
    records = [record(30, kind=SendKind.PROACTIVE)]

    decision = decide(records, kind=SendKind.PROACTIVE, config=config)

    assert decision.allowed is False
    assert decision.reason is QuotaReason.PROACTIVE_TOO_SOON


def test_proactive_allowed_after_gap_elapsed() -> None:
    config = SendQuotaConfig(proactive_daily=5, proactive_min_gap_minutes=120)
    records = [record(121, kind=SendKind.PROACTIVE)]

    assert decide(records, kind=SendKind.PROACTIVE, config=config).allowed is True


def test_passive_replies_do_not_consume_the_proactive_budget() -> None:
    """被 @ 了回了三条，不代表"今天已经主动过一次"。"""
    records = [record(10), record(20), record(30)]

    decision = decide(records, kind=SendKind.PROACTIVE)

    assert decision.allowed is True


# -------------------------------------------------------------------- 配置
@pytest.mark.parametrize(
    "field", ["passive_hourly", "passive_daily", "proactive_daily", "proactive_min_gap_minutes"]
)
def test_negative_config_is_rejected(field: str) -> None:
    with pytest.raises(InvalidValueError):
        SendQuotaConfig(**{field: -1})


def test_zero_means_never() -> None:
    """配额设 0 应当是"永不发送"，而不是"不限"——安全默认值必须是关。"""
    decision = decide([], config=SendQuotaConfig(passive_hourly=0))

    assert decision.allowed is False
    assert decision.reason is QuotaReason.HOURLY_LIMIT


def test_decision_is_replayable() -> None:
    records = [record(10), record(70)]

    first = decide(records)
    second = decide(records)

    assert first == second
