from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.shared.domain.channel_capability import (
    AckSemantics,
    ChannelCapabilities,
    ChannelKind,
    ChannelNegotiator,
    DegradationKind,
    DeliverySemantics,
    OutboundFormat,
    OutboundIntent,
    PresentationCapabilities,
    capabilities_for,
)
from nexus.shared.domain.delivery import PostponeReason
from nexus.shared.domain.errors import InvalidValueError

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)


def intent(**overrides: object) -> OutboundIntent:
    base: dict[str, object] = {"text": "先清日志再扩容。"}
    base.update(overrides)
    return OutboundIntent(**base)  # type: ignore[arg-type]


def negotiate(caps: ChannelCapabilities, **kwargs: object) -> object:
    payload: dict[str, object] = {"now": NOW}
    payload.update(kwargs)
    return ChannelNegotiator.negotiate(caps, intent(**payload.pop("intent", {})), **payload)  # type: ignore[arg-type]


# --------------------------------------------------------------------- 预设


def test_desktop_preset_has_no_passive_window() -> None:
    caps = capabilities_for(ChannelKind.WECHAT_DESKTOP)

    assert caps.has_passive_window is False
    assert caps.delivery.requires_foreground is True
    assert caps.delivery.supports_retry is False
    assert caps.delivery.ack_semantics is AckSemantics.VERIFIED_OR_FAILED


def test_official_account_has_five_second_deadline() -> None:
    caps = capabilities_for(ChannelKind.WECHAT_MP)

    assert caps.has_passive_window is True
    assert caps.delivery.passive_reply_deadline_seconds == 5


def test_weixin_kf_has_forty_eight_hour_window() -> None:
    caps = capabilities_for(ChannelKind.WEIXIN_KF)

    assert caps.has_reply_window is True
    assert caps.delivery.reply_window_hours == 48


def test_unknown_kind_falls_back_to_text_only() -> None:
    caps = capabilities_for(ChannelKind.WECOM_GROUP_BOT)

    assert caps.presentation.formats == frozenset({OutboundFormat.TEXT})
    assert caps.delivery.supports_proactive is False


def test_text_is_mandatory_for_every_preset() -> None:
    for kind in ChannelKind:
        caps = capabilities_for(kind)
        assert OutboundFormat.TEXT in caps.presentation.formats, kind


# --------------------------------------------------------------------- 不变量


def test_non_text_only_channel_is_rejected() -> None:
    with pytest.raises(InvalidValueError):
        PresentationCapabilities(formats=frozenset({OutboundFormat.VOICE}))


def test_non_positive_text_limit_is_rejected() -> None:
    with pytest.raises(InvalidValueError):
        PresentationCapabilities(max_text_chars=0)


def test_blank_intent_is_rejected() -> None:
    with pytest.raises(InvalidValueError):
        OutboundIntent(text="   ")


def test_invalid_window_values_are_rejected() -> None:
    with pytest.raises(InvalidValueError):
        DeliverySemantics(reply_window_hours=0)


# --------------------------------------------------------------------- 格式降级


def test_unsupported_format_downgrades_to_text() -> None:
    caps = capabilities_for(ChannelKind.WECHAT_MP)

    result = ChannelNegotiator.negotiate(
        caps, intent(format=OutboundFormat.VOICE, text="语音内容"), now=NOW
    )

    assert result.format is OutboundFormat.TEXT
    assert [item.kind for item in result.degradations] == [DegradationKind.FORMAT_DOWNGRADED]


def test_supported_format_is_kept() -> None:
    caps = capabilities_for(ChannelKind.WEBCHAT)

    result = ChannelNegotiator.negotiate(caps, intent(format=OutboundFormat.CARD), now=NOW)

    assert result.format is OutboundFormat.CARD
    assert result.degradations == ()


# --------------------------------------------------------------------- 截断


def test_long_text_is_truncated_at_limit() -> None:
    caps = capabilities_for(ChannelKind.WECHAT_DESKTOP)
    long_text = "字" * (caps.presentation.max_text_chars + 100)

    result = ChannelNegotiator.negotiate(caps, intent(text=long_text), now=NOW)

    assert result.text.endswith("…")
    assert len(result.text) == caps.presentation.max_text_chars
    assert [item.kind for item in result.degradations] == [DegradationKind.TEXT_TRUNCATED]


def test_short_text_is_not_truncated() -> None:
    result = ChannelNegotiator.negotiate(
        capabilities_for(ChannelKind.WECHAT_DESKTOP), intent(), now=NOW
    )

    assert result.text == "先清日志再扩容。"
    assert result.degradations == ()


# --------------------------------------------------------------------- 主动消息


def test_proactive_is_blocked_when_unsupported() -> None:
    caps = capabilities_for(ChannelKind.WECHAT_MP)

    result = ChannelNegotiator.negotiate(caps, intent(is_proactive=True), now=NOW)

    assert result.feasible is False
    assert result.blocked_reason == DegradationKind.PROACTIVE_DISALLOWED.value


def test_proactive_allowed_for_kf() -> None:
    result = ChannelNegotiator.negotiate(
        capabilities_for(ChannelKind.WEIXIN_KF), intent(is_proactive=True), now=NOW
    )

    assert result.feasible is True


# --------------------------------------------------------------------- 时间窗口


def test_passive_window_marks_deferred_when_expired() -> None:
    caps = capabilities_for(ChannelKind.WECHAT_MP)

    result = ChannelNegotiator.negotiate(caps, intent(), now=NOW, within_service_window=False)

    assert result.timing.deferred is True
    assert result.timing.defer_reason == "passive_ack_window"


def test_passive_channel_sends_immediately_within_window() -> None:
    caps = capabilities_for(ChannelKind.WECHAT_MP)

    result = ChannelNegotiator.negotiate(caps, intent(), now=NOW, within_service_window=True)

    assert result.timing.deferred is False


def test_kf_window_is_exposed_as_expiry() -> None:
    caps = capabilities_for(ChannelKind.WEIXIN_KF)
    last_inbound = NOW - timedelta(hours=1)

    result = ChannelNegotiator.negotiate(caps, intent(), now=NOW, last_inbound_at=last_inbound)

    assert result.timing.expires_at == last_inbound + timedelta(hours=48)


def test_kf_window_expired_pushes_to_deferred() -> None:
    caps = capabilities_for(ChannelKind.WEIXIN_KF)
    last_inbound = NOW - timedelta(hours=49)

    result = ChannelNegotiator.negotiate(caps, intent(), now=NOW, last_inbound_at=last_inbound)

    assert result.timing.defer_reason == PostponeReason.RATE_LIMIT.value


def test_channel_without_window_is_immediate() -> None:
    result = ChannelNegotiator.negotiate(capabilities_for(ChannelKind.WEBCHAT), intent(), now=NOW)

    assert result.timing.deferred is False


# --------------------------------------------------------------------- 叠加平台策略


def test_postpone_overrides_timing_reason() -> None:
    caps = capabilities_for(ChannelKind.WEBCHAT)
    base = ChannelNegotiator.negotiate(caps, intent(), now=NOW)

    updated = ChannelNegotiator.with_postpone(caps, PostponeReason.QUIET_HOURS, base)

    assert updated.timing.defer_reason == PostponeReason.QUIET_HOURS.value
    assert updated.text == base.text


# --------------------------------------------------------------------- 覆盖 P4-R7


def test_p4_r7_channel_reason_is_injected_by_capability_not_domain() -> None:
    """passive_ack_window 只可能由能力协商产生，领域枚举里不存在该值。"""
    from nexus.shared.domain.delivery import PostponeReason

    values = {item.value for item in PostponeReason}
    assert "passive_ack_window" not in values

    result = ChannelNegotiator.negotiate(
        capabilities_for(ChannelKind.WECHAT_MP),
        intent(),
        now=NOW,
        within_service_window=False,
    )
    assert result.timing.defer_reason == "passive_ack_window"
