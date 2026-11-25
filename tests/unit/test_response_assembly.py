"""CanonicalResponse 装配测试。

`build_response` 的返回类型就是契约模型本身，因此这里断言的是**模型属性**，
而不是 dict 键——字段名拼错会在 mypy 阶段就被拦住。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from nexus.contracts.canonical_response import (
    Action,
    CanonicalResponse,
    DeferReason,
    OutboundPart2,
)
from nexus.modules.conversation.application.reply import ReplyDraft
from nexus.modules.conversation.application.reply_pipeline import ReplyOutcome
from nexus.modules.conversation.application.response import (
    POSTPONE_TO_CONTRACT,
    DeliveryPlan,
    ResponseContext,
    build_idempotency_key,
    build_response,
)
from nexus.modules.conversation.domain.output_policy import (
    Claim,
    ClaimVerification,
    DisclosureDecision,
    DisclosureScope,
    OutputPolicyDecision,
)
from nexus.modules.conversation.domain.participation import (
    ParticipationDecision,
    ParticipationReason,
)
from nexus.shared.application.llm import LlmUsage
from nexus.shared.domain.delivery import PostponeReason
from nexus.shared.domain.sensitivity import Sensitivity

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
USAGE = LlmUsage(input_tokens=900, cached_tokens=800, output_tokens=30)


def context(**overrides: object) -> ResponseContext:
    base: dict[str, object] = {
        "tenant_id": "t1",
        "workspace_id": "w1",
        "conversation_id": "c1",
        "scope": DisclosureScope.CURRENT_CONVERSATION,
        "created_at": NOW,
        "idempotency_key": "resp:c1:abc",
        "channel_type": "wechat_desktop",
        "channel_instance_id": "wx-1",
        "max_chars": 200,
    }
    base.update(overrides)
    return ResponseContext(**base)  # type: ignore[arg-type]


def decision(should_reply: bool = True) -> ParticipationDecision:
    return ParticipationDecision(
        should_reply=should_reply,
        reason=(
            ParticipationReason.DIRECT_MENTION
            if should_reply
            else ParticipationReason.LOW_INFORMATION
        ),
        message_id="m1",
        estimated_cost=5,
        confidence=1.0 if should_reply else 0.0,
    )


def sendable_outcome(
    *, claims: tuple[Claim, ...] = (), tool_calls: tuple[str, ...] = ()
) -> ReplyOutcome:
    return ReplyOutcome(
        decision=decision(),
        draft=ReplyDraft(
            text="先清日志再扩容。",
            model="deepseek-flash",
            usage=USAGE,
            latency_ms=42,
            tool_calls=tool_calls,
        ),
        policy=OutputPolicyDecision(allowed=True, decision=DisclosureDecision.ALLOW),
        claims=claims,
    )


def silenced_outcome() -> ReplyOutcome:
    return ReplyOutcome(decision=decision(should_reply=False))


# --------------------------------------------------------------------- 动作


def test_sendable_produces_reply_action() -> None:
    response = build_response(
        outcome=sendable_outcome(), context=context(), usage=USAGE, latency_ms=42
    )

    assert isinstance(response, CanonicalResponse)
    assert response.action is Action.reply
    assert response.reply_to is not None
    assert response.reply_to.message_id == "m1"
    assert response.content_parts is not None
    assert response.content_parts[0].root.type == "text"
    assert response.content_parts[0].root.text == "先清日志再扩容。"
    # 默认不引用：模型没要求时 reply_to.quote 必须是 false
    assert response.reply_to.quote is False


def test_quote_flag_reaches_the_contract() -> None:
    """引用是协议里的 ``reply_to.quote``，不是正文的一部分。"""
    response = build_response(
        outcome=sendable_outcome(),
        context=context(quote=True, quote_target_text="wxid_a1:\n这句是哪年说的"),
        usage=USAGE,
        latency_ms=42,
    )

    assert response.reply_to is not None
    assert response.reply_to.quote is True
    # 通道要按"屏幕上那行字"定位消息，所以原文随 ext 一起下发。
    # 群聊前缀（wxid_xxx:\n）这里原样带着——剥掉它的是通道的 visible_text，
    # 因为它才知道"屏幕上"到底长什么样。
    assert response.ext is not None
    assert response.ext["quote_target_text"] == "wxid_a1:\n这句是哪年说的"


def test_fenced_sendable_response_marks_channel_preflight_required() -> None:
    response = build_response(
        outcome=sendable_outcome(),
        context=context(
            memory_source_fence_required=True,
            memory_source_refs=("msg:m1", "fact:f1", "episode:e1"),
        ),
        usage=USAGE,
    )

    assert response.ext == {
        "memory_source_fence_required": True,
        "memory_source_refs": ["msg:m1", "fact:f1", "episode:e1"],
    }


def test_mentions_are_carried_as_identities_not_text() -> None:
    """真 @ 走身份，不走正文里的 "@名字"——后者对方收不到提醒。

    名字只作提示（日志/降级文案），真正被 @ 的名字由通道按平台成员表解析。
    """
    ctx = context(mentions=(("wxid_vjxd2y9fhbd422", "李孬蛋"),))

    response = build_response(outcome=sendable_outcome(), context=ctx)

    assert response.mentions is not None
    assert [(item.channel_user_id, item.display_name) for item in response.mentions] == [
        ("wxid_vjxd2y9fhbd422", "李孬蛋")
    ]


def test_no_mentions_field_when_nobody_is_mentioned() -> None:
    response = build_response(outcome=sendable_outcome(), context=context())

    assert response.mentions in (None, [])


def test_mention_without_display_name_is_allowed() -> None:
    """名字是可选提示：通道自己会按群成员表取名，缺了不该让响应非法。"""
    ctx = context(mentions=(("wxid_vjxd2y9fhbd422", ""),))

    response = build_response(outcome=sendable_outcome(), context=ctx)

    assert response.mentions is not None
    assert response.mentions[0].channel_user_id == "wxid_vjxd2y9fhbd422"
    assert response.mentions[0].display_name is None


def test_silenced_produces_no_reply_without_disclosure() -> None:
    response = build_response(outcome=silenced_outcome(), context=context())

    assert response.action is Action.no_reply
    assert response.content_parts is None
    assert response.disclosure is None


def test_participation_reason_is_recorded_on_silence() -> None:
    response = build_response(outcome=silenced_outcome(), context=context())

    assert response.participation is not None
    assert response.participation.reason_code == "low_information"


# --------------------------------------------------------------------- 投递


def test_immediate_delivery_by_default() -> None:
    response = build_response(outcome=sendable_outcome(), context=context())

    assert response.delivery is not None
    assert response.delivery.mode.value == "immediate"
    assert response.delivery.defer_reason is None


def test_deferred_delivery_maps_domain_reason() -> None:
    ctx = context(delivery=DeliveryPlan(postpone=PostponeReason.RATE_LIMIT))

    response = build_response(outcome=sendable_outcome(), context=ctx)

    assert response.delivery is not None
    assert response.delivery.mode.value == "deferred"
    assert response.delivery.defer_reason is DeferReason.rate_limit


def test_deferred_delivery_carries_expiry() -> None:
    expires = NOW + timedelta(hours=48)
    ctx = context(delivery=DeliveryPlan(postpone=PostponeReason.QUIET_HOURS, expires_at=expires))

    response = build_response(outcome=sendable_outcome(), context=ctx)

    assert response.delivery is not None
    assert response.delivery.expires_at == expires


def test_all_domain_postpone_reasons_are_mapped() -> None:
    """穷尽性由测试保证：新增领域原因而不加映射会立刻失败。"""
    assert set(POSTPONE_TO_CONTRACT) == set(PostponeReason)


def test_channel_only_reason_is_not_in_domain_mapping() -> None:
    """渠道硬限制不应出现在领域映射表里。"""
    assert DeferReason.passive_ack_window not in POSTPONE_TO_CONTRACT.values()


# --------------------------------------------------------------------- 门禁


def test_disclosure_mirrors_policy() -> None:
    response = build_response(outcome=sendable_outcome(), context=context())

    assert response.disclosure is not None
    assert response.disclosure.decision.value == "allow"
    assert response.disclosure.scope.value == "current_conversation"


def test_redaction_keeps_gate_verdict_on_no_reply() -> None:
    outcome = ReplyOutcome(
        decision=decision(),
        draft=ReplyDraft(text="大概是磁盘问题。", model="m", usage=USAGE, latency_ms=1),
        policy=OutputPolicyDecision(
            allowed=False,
            decision=DisclosureDecision.REDACT,
            reasons=("partially_supported_claims",),
            redacted_claim_ids=("c1",),
        ),
    )

    response = build_response(outcome=outcome, context=context())

    assert response.action is Action.no_reply
    assert response.disclosure is not None
    assert response.disclosure.decision.value == "redact"
    assert response.disclosure.redacted_claims == ["c1"]


def test_block_is_recorded_on_no_reply() -> None:
    outcome = ReplyOutcome(
        decision=decision(),
        draft=ReplyDraft(text="他不喜欢这个方案。", model="m", usage=USAGE, latency_ms=1),
        policy=OutputPolicyDecision(
            allowed=False,
            decision=DisclosureDecision.BLOCK,
            reasons=("sensitivity_exceeds_scope:private>public",),
        ),
    )

    response = build_response(outcome=outcome, context=context())

    assert response.action is Action.no_reply
    assert response.disclosure is not None
    assert response.disclosure.decision.value == "block"


# --------------------------------------------------------------------- 审计


def test_audit_records_model_call_with_cached_tokens() -> None:
    response = build_response(
        outcome=sendable_outcome(), context=context(), usage=USAGE, latency_ms=42
    )

    assert response.audit is not None
    calls = response.audit.model_calls or []
    assert len(calls) == 1
    assert calls[0].cached_tokens == 800
    assert calls[0].purpose.value == "reply_generation"
    assert calls[0].latency_ms == 42


def test_audit_records_the_tool_calls_that_actually_ran() -> None:
    """``audit.tool_calls`` 必须是真实调用，不能是常量空数组。

    2026-11-24 就是照着这个字段得出"3352 条出站零调用、工具从未执行"的结论，
    而 11-25 实际执行了 20 次 ``who_is``，出站审计依旧全是 ``[]``——只要这个
    字段还是常量，认人一退化就完全看不见。
    """
    response = build_response(
        outcome=sendable_outcome(tool_calls=("who_is", "who_is")), context=context()
    )

    assert response.audit is not None
    assert response.audit.tool_calls == ["who_is", "who_is"]


def test_evidence_refs_are_aggregated() -> None:
    claims = (
        Claim(
            claim_id="c1",
            text="磁盘满了",
            verification=ClaimVerification.SUPPORTED,
            evidence_refs=("msg:1", "msg:2"),
        ),
        Claim(
            claim_id="c2",
            text="两小时前开始",
            verification=ClaimVerification.SUPPORTED,
            evidence_refs=("msg:3",),
        ),
    )

    response = build_response(outcome=sendable_outcome(claims=claims), context=context())

    assert response.audit is not None
    assert response.audit.evidence_refs == ["msg:1", "msg:2", "msg:3"]


# --------------------------------------------------------------------- 作用域与幂等


def test_scope_omits_missing_workspace() -> None:
    response = build_response(outcome=silenced_outcome(), context=context(workspace_id=None))

    assert response.scope.workspace_id is None


def test_scope_includes_workspace_when_present() -> None:
    response = build_response(outcome=silenced_outcome(), context=context())

    assert response.scope.workspace_id == "w1"


def test_idempotency_key_is_deterministic_and_sensitive_to_text() -> None:
    first = build_idempotency_key(conversation_id="c1", reply_to_message_id="m1", text="你好")
    second = build_idempotency_key(conversation_id="c1", reply_to_message_id="m1", text="你好")
    different = build_idempotency_key(conversation_id="c1", reply_to_message_id="m1", text="你好！")

    assert first == second
    assert first != different
    assert first.startswith("resp:c1:")


# --------------------------------------------------------------------- 序列化


def test_response_serialises_to_json_round_trip() -> None:
    response = build_response(
        outcome=sendable_outcome(), context=context(), usage=USAGE, latency_ms=42
    )

    dumped = response.model_dump(mode="json", exclude_none=True)
    again = CanonicalResponse.model_validate(json.loads(json.dumps(dumped, ensure_ascii=False)))

    assert again.action is Action.reply
    assert again.idempotency_key == response.idempotency_key


def test_sensitivity_level_is_not_leaked() -> None:
    """响应只表达 disclosure 结论，不重复事件侧的敏感等级。"""
    response = build_response(outcome=sendable_outcome(), context=context())

    dumped = json.dumps(response.model_dump(mode="json"), ensure_ascii=False)
    assert "sensitivity" not in dumped
    assert Sensitivity.INTERNAL.value not in dumped


def test_sticker_is_emitted_as_a_sticker_media_ref() -> None:
    """表情不新增契约字段：用 ``image`` 段 + ``sticker:<md5>`` 的 media_ref 表达。"""
    md5 = "66047f74cb583db50429ab876947eeaf"
    outcome = sendable_outcome()
    outcome = ReplyOutcome(
        decision=outcome.decision,
        draft=ReplyDraft(
            text="行吧。",
            model="deepseek-flash",
            usage=USAGE,
            latency_ms=42,
            sticker=md5,
        ),
        policy=outcome.policy,
        claims=(),
    )

    response = build_response(outcome=outcome, context=context(), usage=USAGE, latency_ms=42)

    assert response.content_parts is not None
    kinds = [part.root.type for part in response.content_parts]
    assert kinds == ["text", "image"]
    sticker_part = response.content_parts[-1].root
    assert isinstance(sticker_part, OutboundPart2)
    assert sticker_part.media_ref == f"sticker:{md5}"


def test_reply_without_a_sticker_has_only_text_parts() -> None:
    response = build_response(
        outcome=sendable_outcome(), context=context(), usage=USAGE, latency_ms=42
    )

    assert response.content_parts is not None
    assert [part.root.type for part in response.content_parts] == ["text"]


def test_sticker_only_reply_emits_no_empty_text_part() -> None:
    """只发表情时不能塞一个空 text 段：通道会过滤，但审计里就成了"发了一条空消息"。"""
    md5 = "66047f74cb583db50429ab876947eeaf"
    outcome = sendable_outcome()
    outcome = ReplyOutcome(
        decision=outcome.decision,
        draft=ReplyDraft(
            text="",
            model="deepseek-flash",
            usage=USAGE,
            latency_ms=42,
            sticker=md5,
        ),
        policy=outcome.policy,
        claims=(),
    )

    response = build_response(outcome=outcome, context=context(), usage=USAGE, latency_ms=42)

    assert response.content_parts is not None
    assert [part.root.type for part in response.content_parts] == ["image"]
    sticker_part = response.content_parts[0].root
    assert isinstance(sticker_part, OutboundPart2)
    assert sticker_part.media_ref == f"sticker:{md5}"
