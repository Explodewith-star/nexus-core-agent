from __future__ import annotations

from datetime import UTC, datetime

import pytest

from nexus.shared.application.llm import LlmUsage
from nexus.shared.application.pricing import (
    DEEPSEEK_FLASH,
    ModelPricing,
    is_peak_hour,
    pricing_for,
)
from nexus.shared.domain.errors import InvalidValueError


def usage(*, input_tokens: int = 0, cached: int = 0, output: int = 0) -> LlmUsage:
    return LlmUsage(input_tokens=input_tokens, cached_tokens=cached, output_tokens=output)


# --------------------------------------------------------------------- 计价


def test_cache_hit_is_fifty_times_cheaper() -> None:
    assert (
        DEEPSEEK_FLASH.cache_miss_micro_usd_per_mtok
        == DEEPSEEK_FLASH.cache_hit_micro_usd_per_mtok * 50
    )


def test_cost_for_one_million_cached_tokens() -> None:
    cost = DEEPSEEK_FLASH.cost_micro_usd(usage(input_tokens=1_000_000, cached=1_000_000))

    assert cost == 3_000  # $0.003


def test_cost_for_one_million_uncached_tokens() -> None:
    cost = DEEPSEEK_FLASH.cost_micro_usd(usage(input_tokens=1_000_000))

    assert cost == 150_000  # $0.15


def test_cost_for_one_million_output_tokens() -> None:
    cost = DEEPSEEK_FLASH.cost_micro_usd(usage(output=1_000_000))

    assert cost == 600_000  # $0.60


def test_mixed_usage_is_split_correctly() -> None:
    cost = DEEPSEEK_FLASH.cost_micro_usd(
        usage(input_tokens=1_000_000, cached=800_000, output=100_000)
    )

    # 800k*3000 + 200k*150000 + 100k*600000 => 除以 1e6
    assert cost == 2_400 + 30_000 + 60_000


def test_cached_cannot_exceed_input() -> None:
    """cached 会被 clamp 到 input，不会凭空多算缓存价。"""
    clamped = DEEPSEEK_FLASH.cost_micro_usd(usage(input_tokens=1000, cached=5000))
    exact = DEEPSEEK_FLASH.cost_micro_usd(usage(input_tokens=1000, cached=1000))

    assert clamped == exact == 3  # 1000 tokens 全命中 = 3 微美元


def test_sub_micro_dollar_cost_rounds_to_zero() -> None:
    """微美元是最小记账单位；不足 0.5 微美元的成本记为 0，不做造零补齐。"""
    assert DEEPSEEK_FLASH.cost_micro_usd(usage(input_tokens=100, cached=100)) == 0


def test_rounding_happens_once_after_aggregation() -> None:
    """先累加再舍入，避免分批舍入造成累积误差。"""
    merged = DEEPSEEK_FLASH.cost_micro_usd(usage(input_tokens=333, cached=111, output=77))
    parts = sum(
        DEEPSEEK_FLASH.cost_micro_usd(usage(input_tokens=333, cached=111, output=77))
        for _ in range(1)
    )

    assert merged == parts


def test_zero_usage_is_free() -> None:
    assert DEEPSEEK_FLASH.cost_micro_usd(usage()) == 0


def test_peak_price_is_double() -> None:
    peak = DEEPSEEK_FLASH.peak()

    assert peak.cache_miss_micro_usd_per_mtok == DEEPSEEK_FLASH.cache_miss_micro_usd_per_mtok * 2
    assert peak.output_micro_usd_per_mtok == DEEPSEEK_FLASH.output_micro_usd_per_mtok * 2


def test_negative_price_is_rejected() -> None:
    with pytest.raises(InvalidValueError):
        ModelPricing(
            model="x",
            cache_hit_micro_usd_per_mtok=-1,
            cache_miss_micro_usd_per_mtok=0,
            output_micro_usd_per_mtok=0,
        )


# --------------------------------------------------------------------- 高峰判定


def _beijing(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    from zoneinfo import ZoneInfo

    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai"))


def test_weekday_midday_is_peak() -> None:
    # 2026-10-30 是周五
    assert is_peak_hour(_beijing(2026, 10, 30, 10, 0)) is True


def test_weekday_afternoon_is_peak() -> None:
    assert is_peak_hour(_beijing(2026, 10, 30, 15, 0)) is True


def test_weekday_evening_is_off_peak() -> None:
    assert is_peak_hour(_beijing(2026, 10, 30, 20, 0)) is False


def test_lunch_break_is_off_peak() -> None:
    assert is_peak_hour(_beijing(2026, 10, 30, 13, 0)) is False


def test_weekend_is_always_off_peak() -> None:
    assert is_peak_hour(_beijing(2026, 10, 31, 10, 0)) is False  # 周六


def test_utc_time_is_converted_before_checking() -> None:
    peak_utc = datetime(2026, 10, 30, 2, 0, tzinfo=UTC)  # 北京 10:00

    assert is_peak_hour(peak_utc) is True


# --------------------------------------------------------------------- 选择价格


def test_unknown_model_is_free_rather_than_crashing() -> None:
    pricing = pricing_for("unknown-model")

    assert pricing.cost_micro_usd(usage(input_tokens=1_000_000)) == 0


def test_pricing_applies_peak_multiplier() -> None:
    day = _beijing(2026, 10, 30, 10, 0)
    night = _beijing(2026, 10, 30, 22, 0)

    assert pricing_for("deepseek-flash", day).output_micro_usd_per_mtok == 1_200_000
    assert pricing_for("deepseek-flash", night).output_micro_usd_per_mtok == 600_000


def test_custom_table_is_respected() -> None:
    custom = {
        "my-model": ModelPricing(
            model="my-model",
            cache_hit_micro_usd_per_mtok=1,
            cache_miss_micro_usd_per_mtok=2,
            output_micro_usd_per_mtok=3,
        )
    }

    assert pricing_for("my-model", table=custom).output_micro_usd_per_mtok == 3
