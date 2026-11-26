"""把内部结果装配成 ``CanonicalResponse``。

这是平台与渠道之间唯一出站契约的生成点。四条约束：

1. **只有 ``sendable`` 才允许产生 reply 动作**；不可发送时返回 ``no_reply``，
   并保留门禁结论与 reason_code 供审计——"为什么不发"必须可追溯；
2. **出口类型是契约模型本身**，不是裸 dict。装配即校验，字段拼错或类型
   不符在装配时就失败，而不是等到发送方；
3. **claims / disclosure 原样落进契约**，不做二次加工，避免门禁结论在
   序列化过程中被悄悄放宽；
4. **延迟原因分两层**：领域只表达平台策略（``PostponeReason``），渠道硬限制
   （如公众号 5 秒被动回复窗口）由 interface 层在能力协商时注入。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from nexus.contracts.canonical_response import CanonicalResponse, DeferReason
from nexus.modules.conversation.application.reply_pipeline import ReplyOutcome
from nexus.modules.conversation.domain.output_policy import (
    DisclosureScope,
    OutputPolicyDecision,
)
from nexus.shared.application.llm import LlmUsage
from nexus.shared.application.pricing import pricing_for
from nexus.shared.domain.channel_capability import (
    ChannelCapabilities,
    ChannelNegotiator,
    NegotiationResult,
    OutboundFormat,
    OutboundIntent,
)
from nexus.shared.domain.delivery import PostponeReason

#: 领域原因 → 契约原因。``passive_ack_window`` 不在此表内：它属于渠道限制，
#: 领域层不应知道任何具体渠道。测试保证本映射覆盖 ``PostponeReason`` 的全部取值。
POSTPONE_TO_CONTRACT: dict[PostponeReason, DeferReason] = {
    PostponeReason.RATE_LIMIT: DeferReason.rate_limit,
    PostponeReason.QUIET_HOURS: DeferReason.quiet_hours,
    PostponeReason.AWAITING_APPROVAL: DeferReason.awaiting_approval,
    PostponeReason.HUMAN_HANDOFF: DeferReason.human_handoff,
}


@dataclass(frozen=True, kw_only=True)
class DeliveryPlan:
    """投递计划。``postpone`` 为 None 时立即发送。"""

    postpone: PostponeReason | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True, kw_only=True)
class ResponseContext:
    tenant_id: str
    workspace_id: str | None
    conversation_id: str
    scope: DisclosureScope
    created_at: datetime
    idempotency_key: str
    channel_type: str
    channel_instance_id: str
    max_chars: int = 200
    delivery: DeliveryPlan = field(default_factory=DeliveryPlan)
    capabilities: ChannelCapabilities | None = None
    memory_source_fence_required: bool = False
    memory_source_refs: tuple[str, ...] = ()
    quote: bool = False
    """是否要用微信"引用某条消息"的形式发这条回复。"""
    quote_target_text: str = ""
    """被引用的那条消息的原文。

    为什么由平台下发而不是让通道去库里查：微信的 ``local_id`` 跨分片不唯一，
    同一个号可能对应另一条消息（实测本账号有一万多组同号行）。通道按它去反查，
    最坏的结果是引用了错误的那一条。平台手里本来就有这条消息的正文。
    """
    voice: dict[str, str] | None = None
    """这一轮请通道**用语音发**（``{"mode": "voice", "reason": ...}``）。

    放在 ``ext`` 而不是 ``content_parts`` 里，是因为契约的 ``voice`` 段需要一个
    已上传的 ``media_ref``，而这段音频是通道现场合成、平台上并不存在这个对象。
    ``ext`` 本来就是自由扩展区，不必为它动跨语言契约。

    **通道拿不到语音能力时必须退回文字**——这里是"建议"，不是"义务"。
    """
    mentions: tuple[tuple[str, str], ...] = ()
    """这一轮要**真正 @ 到**的人，``(channel_user_id, display_name)``。

    为什么是身份而不是"在正文里写 @名字"：微信的真提及是消息里的
    ``atuserlist``，由平台在选中成员时生成；正文里拼一个 ``@李孬蛋`` 只是纯文本，
    被 @ 的人**收不到提醒**——真机实测她这么写过，对方完全没反应。

    名单由生成侧按"本会话出现过的人"限定（见 ``ReplyGenerator._resolve_mention``），
    通道侧再按平台成员表核对一次名字，查不到就降级为普通文本。
    """


def build_idempotency_key(*, conversation_id: str, reply_to_message_id: str, text: str) -> str:
    """同一目标 + 同一文本 → 同一键。重试不会产生重复消息。"""
    digest = hashlib.sha256(
        f"{conversation_id}\x00{reply_to_message_id}\x00{text}".encode()
    ).hexdigest()
    return f"resp:{conversation_id}:{digest[:24]}"


def build_response(
    *,
    outcome: ReplyOutcome,
    context: ResponseContext,
    usage: LlmUsage | None = None,
    latency_ms: int = 0,
    provider: str = "deepseek",
    model: str = "deepseek-flash",
) -> CanonicalResponse:
    """装配并校验成 ``CanonicalResponse``。"""
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "response_id": context.idempotency_key,
        "created_at": context.created_at,
        "scope": _scope(context),
        "channel": {
            "channel_type": context.channel_type,
            "channel_instance_id": context.channel_instance_id,
        },
        "conversation_id": context.conversation_id,
        "participation": {
            "reason_code": outcome.decision.reason.value,
            "autonomy_cost": outcome.decision.estimated_cost,
            "confidence": outcome.decision.confidence,
        },
        "idempotency_key": context.idempotency_key,
    }

    if outcome.policy is not None:
        payload["disclosure"] = _disclosure(outcome.policy, context.scope)
    if context.memory_source_fence_required:
        payload["ext"] = {
            "memory_source_fence_required": True,
            "memory_source_refs": list(context.memory_source_refs),
        }
    if context.quote:
        # 引用需要"引用哪一条"的原文：微信只能按屏幕上那行字定位消息。
        target = (context.quote_target_text or "").strip()
        if target:
            payload.setdefault("ext", {})["quote_target_text"] = target[:200]
    if context.voice:
        payload.setdefault("ext", {})["voice"] = dict(context.voice)
    if context.mentions:
        payload["mentions"] = [
            {"channel_user_id": user_id, **({"display_name": name} if name else {})}
            for user_id, name in context.mentions
        ]

    if not outcome.sendable:
        payload["action"] = "no_reply"
        # 模型被调用过就必须记成本，哪怕最后判定不发。
        # 这条分支原先写死空 audit，于是"模型自己拒说"的决策在账面上是零成本——
        # 而实际上每次都花了钱，成本统计会系统性偏低。
        payload["audit"] = (
            _audit(outcome, usage, latency_ms, provider, model, at=context.created_at)
            if usage is not None
            else {"evidence_refs": [], "memory_refs": [], "tool_calls": []}
        )
        return CanonicalResponse.model_validate(payload)

    draft = outcome.draft
    if draft is None:
        raise ValueError("sendable 成立时 draft 必须存在")

    payload["action"] = "reply"
    payload["reply_to"] = {"message_id": outcome.decision.message_id, "quote": context.quote}

    negotiation = _negotiate(context, draft.text)
    if negotiation is not None and not negotiation.feasible:
        payload["action"] = "no_reply"
        payload["render"] = {
            "preferred_format": "plain_text",
            "max_chars": context.max_chars,
            "fallback_chain": ["plain_text"],
            "capability_check": "unknown",
        }
        payload["audit"] = _audit(
            outcome, usage, latency_ms, provider, model, at=context.created_at
        )
        return CanonicalResponse.model_validate(payload)

    # 一个 text part 就是通道侧要单独发的一条消息（W3 分条）。
    # 契约本来就是数组，所以这件事不需要改 schema——只是以前永远只有一个元素。
    if negotiation is not None:
        parts: tuple[str, ...] = (negotiation.text,)
    elif draft.parts:
        parts = draft.parts
    elif draft.text.strip():
        parts = (draft.text,)
    else:
        # **只发表情**：正文为空时不要塞一个空 text part —— 通道侧虽然会过滤掉，
        # 但空段在审计里会被算成"发了一条空消息"。
        parts = ()
    payload["content_parts"] = [{"type": "text", "text": item} for item in parts]
    if draft.sticker:
        # 表情用 ``image`` 段 + ``sticker:<md5>`` 的 media_ref 表达：
        # 契约的 ``media_ref`` 本来就是自由字符串，而通道要的是"哪张表情"，
        # 不是"一个上传过的媒体引用"。不新增跨语言字段。
        payload["content_parts"].append({"type": "image", "media_ref": f"sticker:{draft.sticker}"})
    if not parts:
        payload.pop("mentions", None)
        payload["reply_to"]["quote"] = False
        if "ext" in payload:
            payload["ext"].pop("quote_target_text", None)
            payload["ext"].pop("voice", None)
    payload["delivery"] = _delivery(context.delivery, negotiation)
    payload["render"] = _render(context, negotiation)
    payload["audit"] = _audit(outcome, usage, latency_ms, provider, model, at=context.created_at)
    return CanonicalResponse.model_validate(payload)


def _negotiate(context: ResponseContext, text: str) -> NegotiationResult | None:
    """能力协商。未声明能力时返回 None（保持向后兼容）。"""
    if context.capabilities is None:
        return None
    return ChannelNegotiator.negotiate(
        context.capabilities,
        OutboundIntent(text=text, format=OutboundFormat.TEXT),
        now=context.created_at,
    )


def _render(context: ResponseContext, negotiation: NegotiationResult | None) -> dict[str, Any]:
    max_chars = context.max_chars
    capability_check = "pass"
    if context.capabilities is not None:
        max_chars = min(max_chars, context.capabilities.presentation.max_text_chars)
    if negotiation is not None and negotiation.degradations:
        capability_check = "degraded"
    return {
        "preferred_format": "plain_text",
        "max_chars": max_chars,
        "fallback_chain": ["plain_text"],
        "capability_check": capability_check,
    }


def _scope(context: ResponseContext) -> dict[str, Any]:
    scope: dict[str, Any] = {"tenant_id": context.tenant_id}
    if context.workspace_id:
        scope["workspace_id"] = context.workspace_id
    return scope


def _delivery(plan: DeliveryPlan, negotiation: NegotiationResult | None = None) -> dict[str, Any]:
    """平台策略优先，其次渠道能力协商结论。"""
    if plan.postpone is not None:
        payload: dict[str, Any] = {
            "mode": "deferred",
            "defer_reason": POSTPONE_TO_CONTRACT[plan.postpone].value,
        }
        if plan.expires_at is not None:
            payload["expires_at"] = plan.expires_at
        return payload

    if negotiation is not None and negotiation.timing.deferred:
        deferred: dict[str, Any] = {
            "mode": "deferred",
            "defer_reason": negotiation.timing.defer_reason,
        }
        if negotiation.timing.expires_at is not None:
            deferred["expires_at"] = negotiation.timing.expires_at
        return deferred

    immediate: dict[str, Any] = {"mode": "immediate"}
    if negotiation is not None and negotiation.timing.expires_at is not None:
        immediate["expires_at"] = negotiation.timing.expires_at
    return immediate


def _disclosure(policy: OutputPolicyDecision, scope: DisclosureScope) -> dict[str, Any]:
    return {
        "scope": scope.value,
        "decision": policy.decision.value,
        "reasons": list(policy.reasons),
        "redacted_claims": list(policy.redacted_claim_ids),
    }


def _audit(
    outcome: ReplyOutcome,
    usage: LlmUsage | None,
    latency_ms: int,
    provider: str,
    model: str,
    *,
    at: datetime,
) -> dict[str, Any]:
    model_calls: list[dict[str, Any]] = []
    if usage is not None:
        model_calls.append(
            {
                "provider": provider,
                "model": model,
                "purpose": "reply_generation",
                "input_tokens": usage.input_tokens,
                "cached_tokens": usage.cached_tokens,
                "output_tokens": usage.output_tokens,
                "latency_ms": latency_ms,
                # 成本必须在这里算出来：契约字段留 null 会让"这个月花了多少钱"
                # 永远无法回答。价格表按 provider×model 维护，高峰时段自动 ×2。
                "cost_micro_usd": pricing_for(model, at).cost_micro_usd(usage),
            }
        )

    evidence: list[str] = []
    for claim in outcome.claims:
        evidence.extend(claim.evidence_refs)

    return {
        "model_calls": model_calls,
        "memory_refs": [],
        "evidence_refs": evidence,
        # **必须写真实调用**。以前这里是常量 ``[]``，于是"她查过 who_is 没有"
        # 在库里永远是"没查过"——2026-11-24 据此把认人问题归因成"工具从未
        # 执行"（真正的原因是契约没注入 + json_mode 冲突，已修）。而 11-25
        # 实际调了 20 次，出站审计依旧全是空数组：只要这个字段还是常量，
        # 任何回归都看不见。
        "tool_calls": list(outcome.draft.tool_calls) if outcome.draft is not None else [],
    }


def total_cost_micro_usd(audit: dict[str, Any]) -> int:
    """从 audit 段汇总本次决策的模型成本（微美元）。

    汇总而不是各存一份：``chat_actions`` 只是审计流，成本要能直接
    ``SELECT sum(cost_micro_usd)``，所以必须是单值。
    """
    calls = audit.get("model_calls")
    if not isinstance(calls, list):
        return 0
    total = 0
    for call in calls:
        if isinstance(call, dict):
            value = call.get("cost_micro_usd")
            if isinstance(value, int):
                total += value
    return total
