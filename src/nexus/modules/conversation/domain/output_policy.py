"""输出策略门（Output Policy Gate）。

对应《开发设计思路》2.2「原始证据约束派生知识」与 2.4「读取权限与披露权限分离」。

三条规则，按顺序执行：

1. **敏感性越界**：内容的敏感等级高于当前披露范围允许的上限 → 一律 block；
2. **存在无证据陈述**（``unsupported``）→ block，要求重新生成。
   宁可不说，也不能说没有依据的话；
3. **存在部分证据陈述**（``partially_supported``）且当前不允许 → redact，
   由调用方删掉这些陈述（或重新生成）后再发。

不变量：标称 ``supported`` / ``partially_supported`` 的陈述**必须带证据引用**，
否则在构造期就抛错——这类错误不应该留到运行时才发现。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.domain.sensitivity import Sensitivity


class DisclosureScope(StrEnum):
    CURRENT_CONVERSATION = "current_conversation"
    CURRENT_WORKSPACE = "current_workspace"
    TENANT_PUBLIC = "tenant_public"


class ClaimVerification(StrEnum):
    SUPPORTED = "supported"
    PARTIALLY_SUPPORTED = "partially_supported"
    UNSUPPORTED = "unsupported"
    NOT_REQUIRED = "not_required"


class DisclosureDecision(StrEnum):
    ALLOW = "allow"
    REDACT = "redact"
    BLOCK = "block"


_NON_NEGOTIABLE: dict[DisclosureScope, Sensitivity] = {
    DisclosureScope.CURRENT_CONVERSATION: Sensitivity.PRIVATE,
    DisclosureScope.CURRENT_WORKSPACE: Sensitivity.INTERNAL,
    DisclosureScope.TENANT_PUBLIC: Sensitivity.PUBLIC,
}


@dataclass(frozen=True, kw_only=True)
class Claim(ValueObject):
    """回复中的一条可核查陈述。"""

    claim_id: str
    text: str
    verification: ClaimVerification
    evidence_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.claim_id:
            raise InvalidValueError("claim_id 不能为空")
        needs_evidence = self.verification in {
            ClaimVerification.SUPPORTED,
            ClaimVerification.PARTIALLY_SUPPORTED,
        }
        if needs_evidence and not self.evidence_refs:
            raise InvalidValueError(
                "标称为有证据的陈述必须携带 evidence_refs",
                claim_id=self.claim_id,
                verification=self.verification.value,
            )


@dataclass(frozen=True, kw_only=True)
class OutputPolicyDecision:
    allowed: bool
    decision: DisclosureDecision
    reasons: tuple[str, ...] = ()
    redacted_claim_ids: tuple[str, ...] = ()
    blocked_claim_ids: tuple[str, ...] = ()


class OutputPolicy:
    """无状态策略对象。"""

    def __init__(
        self,
        *,
        scope_limits: Mapping[DisclosureScope, Sensitivity] | None = None,
        allow_partially_supported: bool = False,
    ) -> None:
        self._limits = dict(_NON_NEGOTIABLE if scope_limits is None else scope_limits)
        self._allow_partial = allow_partially_supported

    def evaluate(
        self,
        *,
        claims: tuple[Claim, ...],
        scope: DisclosureScope,
        sensitivity: Sensitivity,
    ) -> OutputPolicyDecision:
        limit = self._limits.get(scope, Sensitivity.PUBLIC)

        if sensitivity.exceeds(limit):
            return OutputPolicyDecision(
                allowed=False,
                decision=DisclosureDecision.BLOCK,
                reasons=(f"sensitivity_exceeds_scope:{sensitivity.value}>{limit.value}",),
            )

        unsupported = tuple(
            claim.claim_id
            for claim in claims
            if claim.verification is ClaimVerification.UNSUPPORTED
        )
        if unsupported:
            return OutputPolicyDecision(
                allowed=False,
                decision=DisclosureDecision.BLOCK,
                reasons=("unsupported_claims",),
                blocked_claim_ids=unsupported,
            )

        partial = tuple(
            claim.claim_id
            for claim in claims
            if claim.verification is ClaimVerification.PARTIALLY_SUPPORTED
        )
        if partial and not self._allow_partial:
            return OutputPolicyDecision(
                allowed=False,
                decision=DisclosureDecision.REDACT,
                reasons=("partially_supported_claims",),
                redacted_claim_ids=partial,
            )

        return OutputPolicyDecision(
            allowed=True,
            decision=DisclosureDecision.ALLOW,
        )
