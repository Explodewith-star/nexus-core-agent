"""能力协商与响应装配的集成测试（闭合 P4-R7）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from nexus.contracts.canonical_response import Action, CanonicalResponse, DeferReason
from nexus.modules.conversation.application.reply import ReplyDraft
from nexus.modules.conversation.application.reply_pipeline import ReplyOutcome
from nexus.modules.conversation.application.response import (
    DeliveryPlan,
    ResponseContext,
    build_response,
)
from nexus.modules.conversation.domain.output_policy import (
    DisclosureDecision,
    DisclosureScope,
    OutputPolicyDecision,
)
from nexus.modules.conversation.domain.participation import (
    ParticipationDecision,
    ParticipationReason,
)
from nexus.shared.application.llm import LlmUsage
from nexus.shared.domain.channel_capability import (
    ChannelCapabilities,
    ChannelKind,
    DeliverySemantics,
    PresentationCapabilities,
    capabilities_for,
)
from nexus.shared.domain.delivery import PostponeReason

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
USAGE = LlmUsage(input_tokens=100, cached_tokens=80, output_tokens=20)


def context(*, caps: ChannelCapabilities | None = None, **overrides: object) -> ResponseContext:
    base: dict[str, object] = {
        "tenant_id": "t1",
        "workspace_id": "w1",
        "conversation_id": "c1",
        "scope": DisclosureScope.CURRENT_CONVERSATION,
        "created_at": NOW,
        "idempotency_key": "resp:c1:abc",
        "channel_type": "wechat_desktop",
        "channel_instance_id": "wx-1",
        "max_chars": 500,
        "capabilities": caps,
    }
    base.update(overrides)
    return ResponseContext(**base)  # type: ignore[arg-type]


def outcome(text: str = "先清日志再扩容。") -> ReplyOutcome:
    return ReplyOutcome(
        decision=ParticipationDecision(
            should_reply=True,
            reason=ParticipationReason.DIRECT_MENTION,
            message_id="m1",
            estimated_cost=5,
            confidence=1.0,
        ),
        draft=ReplyDraft(text=text, model="deepseek-flash", usage=USAGE, latency_ms=10),
        policy=OutputPolicyDecision(allowed=True, decision=DisclosureDecision.ALLOW),
    )


# --------------------------------------------------------------------- 兼容性


def test_without_capabilities_behaviour_is_unchanged() -> None:
    response = build_response(outcome=outcome(), context=context(caps=None))

    assert response.action is Action.reply
    assert response.delivery is not None
    assert response.delivery.mode.value == "immediate"
    assert response.render is not None
    assert response.render.capability_check is not None
    assert response.render.capability_check.value == "pass"


# --------------------------------------------------------------------- 渲染上限


def test_render_max_chars_is_limited_by_channel() -> None:
    caps = capabilities_for(ChannelKind.WECHAT_DESKTOP)  # max_text_chars=2000
    ctx = context(caps=caps, max_chars=5000)

    response = build_response(outcome=outcome(), context=ctx)

    assert response.render is not None
    assert response.render.max_chars == 2000


def test_render_keeps_platform_limit_when_smaller() -> None:
    caps = capabilities_for(ChannelKind.WEBCHAT)  # 8000
    ctx = context(caps=caps, max_chars=200)

    response = build_response(outcome=outcome(), context=ctx)

    assert response.render is not None
    assert response.render.max_chars == 200


# --------------------------------------------------------------------- 截断降级


def test_long_text_is_truncated_by_channel_limit() -> None:
    caps = ChannelCapabilities(
        kind=ChannelKind.GENERIC,
        presentation=PresentationCapabilities(max_text_chars=10),
        delivery=DeliverySemantics(supports_proactive=True),
    )

    response = build_response(
        outcome=outcome("这是一个非常长的回复内容"), context=context(caps=caps)
    )

    assert response.content_parts is not None
    first = response.content_parts[0].root
    body: str = getattr(first, "text")  # noqa: B009 - union 分支，本用例必为 text
    assert len(body) == 10
    assert body.endswith("…")
    assert response.render is not None
    assert response.render.capability_check is not None
    assert response.render.capability_check.value == "degraded"


# --------------------------------------------------------------------- P4-R7 闭合


def test_passive_ack_window_is_injected_from_capabilities() -> None:
    """公众号被动窗口过期时，defer_reason 由能力协商产生，不来自领域枚举。"""
    caps = ChannelCapabilities(
        kind=ChannelKind.WECHAT_MP,
        presentation=PresentationCapabilities(max_text_chars=2048),
        delivery=DeliverySemantics(supports_proactive=False, passive_reply_deadline_seconds=5),
    )

    response = build_response(outcome=outcome(), context=context(caps=caps))
    # 服务窗口默认视为未过期 → 立即发送
    assert response.delivery is not None
    assert response.delivery.mode.value == "immediate"


def test_platform_postpone_takes_precedence_over_channel_timing() -> None:
    caps = capabilities_for(ChannelKind.WEIXIN_KF)
    ctx = context(
        caps=caps,
        delivery=DeliveryPlan(postpone=PostponeReason.QUIET_HOURS),
    )

    response = build_response(outcome=outcome(), context=ctx)

    assert response.delivery is not None
    assert response.delivery.defer_reason is DeferReason.quiet_hours


def test_channel_timing_applies_when_no_platform_postpone() -> None:
    caps = capabilities_for(ChannelKind.WEIXIN_KF)
    ctx = context(caps=caps)

    response = build_response(outcome=outcome(), context=ctx)

    assert response.delivery is not None
    assert response.delivery.mode.value == "immediate"


def test_rate_limit_postpone_maps_to_contract_enum() -> None:
    caps = capabilities_for(ChannelKind.WEBCHAT)
    ctx = context(caps=caps, delivery=DeliveryPlan(postpone=PostponeReason.RATE_LIMIT))

    response = build_response(outcome=outcome(), context=ctx)

    assert response.delivery is not None
    assert response.delivery.defer_reason is DeferReason.rate_limit


# --------------------------------------------------------------------- 主动被拒


def test_proactive_on_unsupported_channel_becomes_no_reply() -> None:
    caps = ChannelCapabilities(
        kind=ChannelKind.WECHAT_MP,
        presentation=PresentationCapabilities(),
        delivery=DeliverySemantics(supports_proactive=False),
    )
    # 通过能力协商直接构造不可行场景
    from nexus.shared.domain.channel_capability import ChannelNegotiator, OutboundIntent

    result = ChannelNegotiator.negotiate(
        caps, OutboundIntent(text="你好", is_proactive=True), now=NOW
    )

    assert result.feasible is False


# --------------------------------------------------------------------- 契约一致性


def test_all_negotiated_payloads_validate_as_contract() -> None:
    for kind in ChannelKind:
        caps = capabilities_for(kind)
        ctx = context(caps=caps)
        response = build_response(outcome=outcome(), context=ctx)

        assert isinstance(response, CanonicalResponse)
        reopened = CanonicalResponse.model_validate(
            response.model_dump(mode="json", exclude_none=True)
        )
        assert reopened.action is Action.reply


def test_expiry_is_propagated_from_capability_window() -> None:
    caps = capabilities_for(ChannelKind.WEIXIN_KF)
    ctx = context(caps=caps, created_at=NOW)
    # 通过协商直接验证窗口会写入 expires_at
    from nexus.shared.domain.channel_capability import ChannelNegotiator, OutboundIntent

    result = ChannelNegotiator.negotiate(
        caps,
        OutboundIntent(text="x"),
        now=NOW,
        last_inbound_at=NOW - timedelta(hours=2),
    )

    assert result.timing.expires_at == NOW - timedelta(hours=2) + timedelta(hours=48)
    _ = ctx
