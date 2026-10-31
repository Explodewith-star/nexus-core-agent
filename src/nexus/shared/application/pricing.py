"""模型计价与成本核算。

DR-004 要求"按 provider × model × 能力记录 token、延迟、请求数"，
并且"以微美元为单位记账，避免浮点累计误差"。

因此价格表统一用 **微美元 / 每百万 token** 表示（整数）：
``3000`` 即 $0.003 / 1M tokens。所有计算走整数，不引入浮点。

**为什么在 application 层而不是 infra**：这里是纯计算 + 一张常量价目表，
没有 IO、没有框架、不读时钟（``is_peak_hour`` 收显式时间）。
用例层要算成本，放在 infra 会迫使「application 依赖 infra」。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from zoneinfo import ZoneInfo

from nexus.shared.application.llm import LlmUsage
from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError

BEIJING = ZoneInfo("Asia/Shanghai")

#: DeepSeek 官方高峰时段（北京时间，工作日）：09:00-12:00、14:00-18:00
_PEAK_WINDOWS: tuple[tuple[time, time], ...] = (
    (time(9, 0), time(12, 0)),
    (time(14, 0), time(18, 0)),
)


@dataclass(frozen=True, kw_only=True)
class ModelPricing(ValueObject):
    """每百万 token 的微美元价格。"""

    model: str
    cache_hit_micro_usd_per_mtok: int
    cache_miss_micro_usd_per_mtok: int
    output_micro_usd_per_mtok: int

    def __post_init__(self) -> None:
        if not self.model:
            raise InvalidValueError("model 不能为空")
        for name in (
            "cache_hit_micro_usd_per_mtok",
            "cache_miss_micro_usd_per_mtok",
            "output_micro_usd_per_mtok",
        ):
            if getattr(self, name) < 0:
                raise InvalidValueError(f"{name} 不能为负", value=getattr(self, name))

    def cost_micro_usd(self, usage: LlmUsage) -> int:
        """按用量计算成本。缓存命中部分单独计价。"""
        cached = min(usage.cached_tokens, usage.input_tokens)
        missed = max(0, usage.input_tokens - cached)

        total = (
            cached * self.cache_hit_micro_usd_per_mtok
            + missed * self.cache_miss_micro_usd_per_mtok
            + usage.output_tokens * self.output_micro_usd_per_mtok
        )
        return (total + 500_000) // 1_000_000

    def peak(self) -> ModelPricing:
        """高峰价 = 低谷价 × 2（DeepSeek 官方规则）。"""
        return ModelPricing(
            model=self.model,
            cache_hit_micro_usd_per_mtok=self.cache_hit_micro_usd_per_mtok * 2,
            cache_miss_micro_usd_per_mtok=self.cache_miss_micro_usd_per_mtok * 2,
            output_micro_usd_per_mtok=self.output_micro_usd_per_mtok * 2,
        )


#: DeepSeek 官方定价（2026-10，低谷价）。以官方页面为准，此处仅作默认值。
DEEPSEEK_FLASH = ModelPricing(
    model="deepseek-flash",
    cache_hit_micro_usd_per_mtok=3_000,
    cache_miss_micro_usd_per_mtok=150_000,
    output_micro_usd_per_mtok=600_000,
)

DEFAULT_PRICING: dict[str, ModelPricing] = {DEEPSEEK_FLASH.model: DEEPSEEK_FLASH}


def is_peak_hour(moment: datetime) -> bool:
    """是否为高峰时段（需传入带时区的时间；非工作日一律低谷）。"""
    local = moment.astimezone(BEIJING)
    if local.weekday() >= 5:
        return False
    return any(start <= local.time() < end for start, end in _PEAK_WINDOWS)


def pricing_for(
    model: str, moment: datetime | None = None, table: dict[str, ModelPricing] | None = None
) -> ModelPricing:
    """取生效价格。未知模型返回零价目，便于先跑通再接账单。"""
    source = table or DEFAULT_PRICING
    base = source.get(model)
    if base is None:
        return ModelPricing(
            model=model,
            cache_hit_micro_usd_per_mtok=0,
            cache_miss_micro_usd_per_mtok=0,
            output_micro_usd_per_mtok=0,
        )
    if moment is not None and is_peak_hour(moment):
        return base.peak()
    return base
