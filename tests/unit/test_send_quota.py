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
    SendScope,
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
    scope: SendScope = SendScope.GROUP,
    config: SendQuotaConfig | None = None,
    global_proactive: int | None = None,
) -> SendQuotaDecision:
    return SendQuotaPolicy(config).decide(
        records,
        kind=kind,
        scope=scope,
        now=NOW,
        global_proactive_used=global_proactive,
    )


def _three_per_hour() -> SendQuotaConfig:
    return SendQuotaConfig(group_hourly=3, group_daily=100)


# --------------------------------------------------- 全局主动上限（兜底）


def test_global_cap_blocks_even_when_this_group_is_clean() -> None:
    """单群额度干净，但跨所有会话的主动总量触顶 → 仍然要拦。

    单群 1 次/天只能保证她在一个群里不吵；群一多就会线性放大，
    而主动发言量恰好是风控重点看的维度。
    """
    config = SendQuotaConfig(proactive_daily=1, proactive_global_daily=15)

    decision = decide([], kind=SendKind.PROACTIVE, config=config, global_proactive=15)

    assert decision.allowed is False
    assert decision.reason is QuotaReason.PROACTIVE_GLOBAL_LIMIT


def test_global_cap_allows_just_below_the_line() -> None:
    config = SendQuotaConfig(proactive_daily=1, proactive_global_daily=15)

    decision = decide([], kind=SendKind.PROACTIVE, config=config, global_proactive=14)

    assert decision.allowed is True
    assert decision.reason is QuotaReason.OK


def test_global_cap_does_not_affect_passive_replies() -> None:
    """全局上限只管她**自己冒出来**的话。被 @ 该回还是得回。"""
    config = SendQuotaConfig(proactive_daily=1, proactive_global_daily=15)

    decision = decide(
        [], kind=SendKind.PASSIVE, config=config, global_proactive=999, scope=SendScope.GROUP
    )

    assert decision.allowed is True


def test_global_cap_skipped_when_caller_did_not_count() -> None:
    """``None`` = 调用方没查（测试 / 调试入口），跳过全局检查。"""
    config = SendQuotaConfig(proactive_daily=1, proactive_global_daily=15)

    decision = decide([], kind=SendKind.PROACTIVE, config=config, global_proactive=None)

    assert decision.allowed is True


# ------------------------------------------------------------------ 被动配额
def test_empty_ledger_allows() -> None:
    decision = decide([])

    assert decision.allowed is True
    assert decision.reason is QuotaReason.OK
    assert decision.used_hourly == 0


def test_third_send_in_an_hour_is_allowed_when_limit_is_three() -> None:
    """上限 3 = "一小时最多 3 条"。已经发了 2 条时，第 3 条应当放行。"""
    records = [record(50), record(30)]

    decision = decide(records, config=_three_per_hour())

    assert decision.allowed is True
    assert decision.used_hourly == 2


def test_fourth_send_within_an_hour_is_blocked() -> None:
    """已经发了 3 条，再发就变 4 条，超过上限。"""
    records = [record(50), record(30), record(5)]

    decision = decide(records, config=_three_per_hour())

    assert decision.allowed is False
    assert decision.reason is QuotaReason.HOURLY_LIMIT
    assert decision.used_hourly == 3


def test_messages_older_than_an_hour_do_not_count() -> None:
    """滚动窗口：61 分钟前的三条不占这个小时的额度。"""
    records = [record(61), record(90), record(120)]

    assert decide(records, config=_three_per_hour()).allowed is True


def test_daily_limit_blocks_even_when_hourly_is_free() -> None:
    config = SendQuotaConfig(group_hourly=10, group_daily=3)
    records = [record(600), record(500), record(400)]

    decision = decide(records, config=config)

    assert decision.allowed is False
    assert decision.reason is QuotaReason.DAILY_LIMIT


def test_messages_older_than_a_day_do_not_count() -> None:
    config = SendQuotaConfig(group_hourly=10, group_daily=2)
    records = [record(60 * 25), record(60 * 30)]

    assert decide(records, config=config).allowed is True


def test_proactive_sends_count_against_the_hourly_cap() -> None:
    """一小时内总共能发几条，与"这条是谁挑起的"无关——风控看的是总量。"""
    records = [
        record(50, kind=SendKind.PROACTIVE),
        record(30, kind=SendKind.PROACTIVE),
        record(5, kind=SendKind.PROACTIVE),
    ]

    decision = decide(records, kind=SendKind.PASSIVE, config=_three_per_hour())

    assert decision.allowed is False
    assert decision.reason is QuotaReason.HOURLY_LIMIT


# ------------------------------------------------------- 私聊与群聊分开算账
def test_direct_chat_is_not_silenced_after_three_replies() -> None:
    """回归：私聊里一小时回第 4 句必须放行。

    真实事故：一小时里回了 3 句之后，第 4 句被判 ``quota_exceeded``，
    表现为"我问了好几句它只回一次"。根因是把群聊的刷屏上限套到了私聊上——
    私聊里每句都是对方挑起来的，一小时内超过 3 句是对话，不是异常。
    """
    records = [record(50), record(30), record(5)]

    decision = decide(records, scope=SendScope.DIRECT)

    assert decision.allowed is True
    assert decision.used_hourly == 3


def test_same_records_split_by_scope() -> None:
    """同一份流水，群聊该拦、私聊该放——这就是分轴的意义。

    上限在这里显式配，不跟默认值走：默认值会随真实使用调整（2026-10-31 就从
    3/10 一路调到 150/300），而这条用例要钉住的是"两个 scope 走不同上限"这个机制。
    """
    config = SendQuotaConfig(
        direct_hourly=50,
        direct_daily=1000,
        group_hourly=5,
        group_daily=100,
    )
    records = [record(m) for m in range(1, 13)]

    assert decide(records, scope=SendScope.GROUP, config=config).allowed is False
    assert decide(records, scope=SendScope.DIRECT, config=config).allowed is True


def test_direct_daily_limit_still_bites() -> None:
    """私聊放宽不等于不设界：一天的上限照样兜住回复风暴。"""
    config = SendQuotaConfig(direct_hourly=100, direct_daily=5)
    records = [record(600), record(500), record(400), record(300), record(200)]

    decision = decide(records, scope=SendScope.DIRECT, config=config)

    assert decision.allowed is False
    assert decision.reason is QuotaReason.DAILY_LIMIT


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


# ------------------------------------------------- 自发发言的短/中窗口预算
def seconds_ago(seconds: int, *, kind: SendKind = SendKind.AMBIENT) -> SendRecord:
    return SendRecord(conversation_id="c1", sent_at=NOW - timedelta(seconds=seconds), kind=kind)


def test_second_ambient_speech_within_a_minute_is_blocked() -> None:
    """一分钟内对同一个群自己开口第二次就拦。

    真实成因（2026-11-23）：对方连发两张图，她各评了一句，逐条看都"有理由"，
    合起来是两分钟六条。小时/天配额（群 150/500）在这个尺度上等于没有约束。
    """
    decision = decide([seconds_ago(24)], kind=SendKind.AMBIENT)

    assert decision.allowed is False
    assert decision.reason is QuotaReason.AMBIENT_BURST_LIMIT


def test_first_ambient_speech_after_the_window_is_allowed() -> None:
    assert decide([seconds_ago(120)], kind=SendKind.AMBIENT).allowed is True


def test_ambient_mid_window_caps_a_long_run() -> None:
    """短窗口放行了，中窗口还要挡住"每两分钟一句、十分钟五句"。

    两层是不同尺度：短窗口管"别连着说"，中窗口管"别整段都是她在说"。
    """
    records = [seconds_ago(120), seconds_ago(240), seconds_ago(360)]

    decision = decide(records, kind=SendKind.AMBIENT)

    assert decision.allowed is False
    assert decision.reason is QuotaReason.AMBIENT_WINDOW_LIMIT


def test_ambient_budget_ignores_directed_replies() -> None:
    """被 @ 的那几条不占自发预算。

    否则"三个人同时问我"会变成"只能回一个"——那是另一个方向的 bug，
    而且没有任何日志看得出来。
    """
    records = [seconds_ago(10, kind=SendKind.PASSIVE), seconds_ago(20, kind=SendKind.PASSIVE)]

    assert decide(records, kind=SendKind.AMBIENT).allowed is True


def test_ambient_budget_is_separate_from_proactive_daily() -> None:
    """自发发言不吃"一天主动开口一次"的额度。

    这正是 ``SendKind.AMBIENT`` 存在的理由：记被动等于没有约束，记主动会让她
    连"对方接着说、她接着聊"都做不到。
    """
    records = [seconds_ago(600, kind=SendKind.PROACTIVE)]

    assert decide(records, kind=SendKind.AMBIENT).allowed is True


def test_ambient_still_respects_the_group_hourly_cap() -> None:
    """短/中窗口过了，小时上限照样兜底——自发不是不受管。"""
    config = SendQuotaConfig(group_hourly=2, group_daily=100)
    records = [seconds_ago(600), seconds_ago(900)]

    decision = decide(records, kind=SendKind.AMBIENT, config=config)

    assert decision.reason is QuotaReason.HOURLY_LIMIT


# -------------------------------------------------------------------- 配置
@pytest.mark.parametrize(
    "field",
    [
        "direct_hourly",
        "direct_daily",
        "group_hourly",
        "group_daily",
        "proactive_daily",
        "proactive_min_gap_minutes",
        "ambient_burst",
        "ambient_window_limit",
    ],
)
def test_negative_config_is_rejected(field: str) -> None:
    with pytest.raises(InvalidValueError):
        SendQuotaConfig(**{field: -1})


@pytest.mark.parametrize("field", ["ambient_burst_window_seconds", "ambient_window_minutes"])
def test_zero_ambient_window_is_rejected(field: str) -> None:
    """窗口为 0 会让每个窗口都空，等于把这一层静默关掉——必须报错而不是放行。"""
    with pytest.raises(InvalidValueError):
        SendQuotaConfig(**{field: 0})


def test_zero_means_never() -> None:
    """配额设 0 应当是"永不发送"，而不是"不限"——安全默认值必须是关。"""
    decision = decide([], config=SendQuotaConfig(group_hourly=0))

    assert decision.allowed is False
    assert decision.reason is QuotaReason.HOURLY_LIMIT


def test_decision_is_replayable() -> None:
    records = [record(10), record(70)]

    first = decide(records)
    second = decide(records)

    assert first == second


def test_daily_limit_is_not_below_hourly_limit() -> None:
    """日上限低于小时上限等于把小时上限架空——那样调小时数不会有任何效果。"""
    config = SendQuotaConfig()

    assert config.direct_daily >= config.direct_hourly
    assert config.group_daily >= config.group_hourly
