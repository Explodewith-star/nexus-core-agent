"""渠道能力声明与协商。

分两层表达，因为它们的**变更频率与责任方完全不同**：

```text
PresentationCapabilities   能发什么：文本/语音/卡片/图片、长度上限
DeliverySemantics          怎么确认：ack 语义、能否重试、是否需要前台、时间窗口
```

把 ``passive_ack_window``（公众号 5 秒）放在这里而不是领域层，是刻意的：
**渠道硬限制属于渠道知识，不属于平台策略。** 平台只表达"想发什么"，
由协商得出"实际能发什么、什么时候发"。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.delivery import PostponeReason
from nexus.shared.domain.errors import InvalidValueError


class ChannelKind(StrEnum):
    WECHAT_DESKTOP = "wechat_desktop"
    WECHAT_MP = "wechat_mp"
    WEIXIN_KF = "weixin_kf"
    WECOM_APP = "wecom_app"
    WECOM_GROUP_BOT = "wecom_group_bot"
    WEBCHAT = "webchat"
    GENERIC = "generic"


class OutboundFormat(StrEnum):
    TEXT = "text"
    VOICE = "voice"
    IMAGE = "image"
    CARD = "card"


class AckSemantics(StrEnum):
    """发送成功的判定标准。"""

    VERIFIED_OR_FAILED = "verified_or_failed"
    BEST_EFFORT = "best_effort"
    FIRE_AND_FORGET = "fire_and_forget"


@dataclass(frozen=True, kw_only=True)
class PresentationCapabilities(ValueObject):
    formats: frozenset[OutboundFormat] = frozenset({OutboundFormat.TEXT})
    max_text_chars: int = 4000
    supports_quote: bool = False
    supports_mention: bool = False
    supports_edit: bool = False
    supports_recall: bool = False
    supports_reaction: bool = False
    supports_typing: bool = False

    def __post_init__(self) -> None:
        if OutboundFormat.TEXT not in self.formats:
            # 没有文本能力就没有安全降级终点，这是不可接受的配置
            raise InvalidValueError("所有渠道都必须支持文本，否则无法安全降级")
        if self.max_text_chars <= 0:
            raise InvalidValueError("max_text_chars 必须为正")


@dataclass(frozen=True, kw_only=True)
class DeliverySemantics(ValueObject):
    """投递语义。这些字段决定失败时的行为，比呈现能力更关键。"""

    ack_semantics: AckSemantics = AckSemantics.VERIFIED_OR_FAILED
    supports_retry: bool = False
    requires_foreground: bool = False
    supports_proactive: bool = False

    passive_reply_deadline_seconds: int | None = None
    reply_window_hours: float | None = None
    rate_limit_per_hour: int | None = None

    def __post_init__(self) -> None:
        for name in ("passive_reply_deadline_seconds", "rate_limit_per_hour"):
            value = getattr(self, name)
            if value is not None and value <= 0:
                raise InvalidValueError(f"{name} 必须为正", value=value)
        if self.reply_window_hours is not None and self.reply_window_hours <= 0:
            raise InvalidValueError("reply_window_hours 必须为正")


@dataclass(frozen=True, kw_only=True)
class ChannelCapabilities(ValueObject):
    kind: ChannelKind
    presentation: PresentationCapabilities
    delivery: DeliverySemantics
    adapter_version: str = ""

    # ------------------------------------------------------------------ 查询
    @property
    def has_passive_window(self) -> bool:
        """被动回复是否有硬性超时（公众号模式）。"""
        return self.delivery.passive_reply_deadline_seconds is not None

    @property
    def has_reply_window(self) -> bool:
        """是否存在"用户最后发言后 N 小时内可自由回复"的限制。"""
        return self.delivery.reply_window_hours is not None

    def with_quiet_hours(self) -> ChannelCapabilities:
        """占位：能力本身与安静时段无关，安静时段属于平台策略。"""
        return self


# ---------------------------------------------------------------------- 协商


class DegradationKind(StrEnum):
    FORMAT_DOWNGRADED = "format_downgraded"
    TEXT_TRUNCATED = "text_truncated"
    PROACTIVE_DISALLOWED = "proactive_disallowed"


@dataclass(frozen=True, kw_only=True)
class Degradation(ValueObject):
    kind: DegradationKind
    detail: str


@dataclass(frozen=True, kw_only=True)
class OutboundIntent(ValueObject):
    """平台"想发什么"。渠道无关。"""

    text: str
    format: OutboundFormat = OutboundFormat.TEXT
    reply_to_message_id: str | None = None
    quote: bool = False
    is_proactive: bool = False

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise InvalidValueError("text 不能为空白")


@dataclass(frozen=True, kw_only=True)
class Timing(ValueObject):
    """什么时候发。``defer_reason`` 为 None 表示立即。"""

    defer_reason: str | None = None
    send_after: datetime | None = None
    expires_at: datetime | None = None

    @property
    def deferred(self) -> bool:
        return self.defer_reason is not None


@dataclass(frozen=True, kw_only=True)
class NegotiationResult(ValueObject):
    feasible: bool
    format: OutboundFormat
    text: str
    timing: Timing
    degradations: tuple[Degradation, ...] = ()
    blocked_reason: str | None = None


class ChannelNegotiator:
    """能力协商。无状态、纯函数式。"""

    @staticmethod
    def negotiate(
        capabilities: ChannelCapabilities,
        intent: OutboundIntent,
        *,
        now: datetime,
        last_inbound_at: datetime | None = None,
        within_service_window: bool = True,
    ) -> NegotiationResult:
        """把"想发什么"换算成"实际能发什么、什么时候发"。"""
        presentation = capabilities.presentation
        delivery = capabilities.delivery
        degradations: list[Degradation] = []

        if intent.is_proactive and not delivery.supports_proactive:
            return NegotiationResult(
                feasible=False,
                format=OutboundFormat.TEXT,
                text="",
                timing=Timing(),
                blocked_reason=DegradationKind.PROACTIVE_DISALLOWED.value,
            )

        output_format = intent.format
        if output_format not in presentation.formats:
            degradations.append(
                Degradation(
                    kind=DegradationKind.FORMAT_DOWNGRADED,
                    detail=f"{output_format.value}->text",
                )
            )
            output_format = OutboundFormat.TEXT

        text = intent.text.strip()
        if len(text) > presentation.max_text_chars:
            text = text[: presentation.max_text_chars - 1] + "…"
            degradations.append(
                Degradation(
                    kind=DegradationKind.TEXT_TRUNCATED,
                    detail=f"max={presentation.max_text_chars}",
                )
            )

        timing = ChannelNegotiator._timing(
            capabilities,
            now=now,
            last_inbound_at=last_inbound_at,
            within_service_window=within_service_window,
        )

        return NegotiationResult(
            feasible=True,
            format=output_format,
            text=text,
            timing=timing,
            degradations=tuple(degradations),
        )

    @staticmethod
    def _timing(
        capabilities: ChannelCapabilities,
        *,
        now: datetime,
        last_inbound_at: datetime | None,
        within_service_window: bool,
    ) -> Timing:
        delivery = capabilities.delivery

        if delivery.passive_reply_deadline_seconds is not None and not within_service_window:
            # 公众号：被动回复窗口已过，改走客服消息异步补发
            return Timing(defer_reason="passive_ack_window")

        if delivery.reply_window_hours is not None and last_inbound_at is not None:
            deadline = last_inbound_at + timedelta(hours=delivery.reply_window_hours)
            if now < deadline:
                return Timing(expires_at=deadline)
            return Timing(defer_reason=PostponeReason.RATE_LIMIT.value)

        return Timing()

    @staticmethod
    def with_postpone(
        capabilities: ChannelCapabilities, reason: PostponeReason, result: NegotiationResult
    ) -> NegotiationResult:
        """在已有协商结果上叠加平台侧延迟原因（如静默时段）。"""
        _ = capabilities
        return replace(result, timing=replace(result.timing, defer_reason=reason.value))


# ---------------------------------------------------------------------- 预设

_DESKTOP = ChannelCapabilities(
    kind=ChannelKind.WECHAT_DESKTOP,
    presentation=PresentationCapabilities(
        formats=frozenset({OutboundFormat.TEXT, OutboundFormat.IMAGE}),
        max_text_chars=2000,
        supports_quote=True,
        supports_mention=True,
        supports_recall=True,
    ),
    delivery=DeliverySemantics(
        ack_semantics=AckSemantics.VERIFIED_OR_FAILED,
        supports_retry=False,  # 重试会造成重复消息
        requires_foreground=True,  # UIA 会抢焦点
        supports_proactive=True,
    ),
)

_MP = ChannelCapabilities(
    kind=ChannelKind.WECHAT_MP,
    presentation=PresentationCapabilities(
        formats=frozenset({OutboundFormat.TEXT, OutboundFormat.IMAGE}),
        max_text_chars=2048,
    ),
    delivery=DeliverySemantics(
        ack_semantics=AckSemantics.BEST_EFFORT,
        supports_retry=True,
        supports_proactive=False,  # 需 48h 客服消息窗口
        passive_reply_deadline_seconds=5,
    ),
)

_WXKF = ChannelCapabilities(
    kind=ChannelKind.WEIXIN_KF,
    presentation=PresentationCapabilities(
        formats=frozenset({OutboundFormat.TEXT, OutboundFormat.IMAGE, OutboundFormat.CARD}),
        max_text_chars=2048,
        supports_typing=True,
    ),
    delivery=DeliverySemantics(
        ack_semantics=AckSemantics.BEST_EFFORT,
        supports_retry=True,
        supports_proactive=True,
        reply_window_hours=48,
    ),
)

_WECOM = ChannelCapabilities(
    kind=ChannelKind.WECOM_APP,
    presentation=PresentationCapabilities(
        formats=frozenset(
            {OutboundFormat.TEXT, OutboundFormat.IMAGE, OutboundFormat.VOICE, OutboundFormat.CARD}
        ),
        max_text_chars=2048,
        supports_quote=True,
        supports_mention=True,
        supports_edit=False,
        supports_recall=False,
    ),
    delivery=DeliverySemantics(
        ack_semantics=AckSemantics.BEST_EFFORT,
        supports_retry=True,
        supports_proactive=True,
        rate_limit_per_hour=600,
    ),
)

_WEB = ChannelCapabilities(
    kind=ChannelKind.WEBCHAT,
    presentation=PresentationCapabilities(
        formats=frozenset(
            {OutboundFormat.TEXT, OutboundFormat.IMAGE, OutboundFormat.VOICE, OutboundFormat.CARD}
        ),
        max_text_chars=8000,
        supports_quote=True,
        supports_edit=True,
        supports_recall=True,
        supports_reaction=True,
        supports_typing=True,
    ),
    delivery=DeliverySemantics(
        ack_semantics=AckSemantics.VERIFIED_OR_FAILED,
        supports_retry=True,
        supports_proactive=True,
    ),
)

PRESETS: dict[ChannelKind, ChannelCapabilities] = {
    ChannelKind.WECHAT_DESKTOP: _DESKTOP,
    ChannelKind.WECHAT_MP: _MP,
    ChannelKind.WEIXIN_KF: _WXKF,
    ChannelKind.WECOM_APP: _WECOM,
    ChannelKind.WEBCHAT: _WEB,
}


def capabilities_for(kind: ChannelKind) -> ChannelCapabilities:
    preset = PRESETS.get(kind)
    if preset is None:
        return ChannelCapabilities(
            kind=kind,
            presentation=PresentationCapabilities(),
            delivery=DeliverySemantics(),
        )
    return preset
