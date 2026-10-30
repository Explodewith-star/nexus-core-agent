from __future__ import annotations

import pytest

from nexus.modules.conversation.domain.output_policy import (
    Claim,
    ClaimVerification,
    DisclosureDecision,
    DisclosureScope,
    OutputPolicy,
)
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.domain.sensitivity import Sensitivity


def claim(
    claim_id: str = "c1",
    verification: ClaimVerification = ClaimVerification.SUPPORTED,
    evidence: tuple[str, ...] = ("msg:1",),
) -> Claim:
    return Claim(
        claim_id=claim_id,
        text="服务器磁盘满了",
        verification=verification,
        evidence_refs=evidence,
    )


# --------------------------------------------------------------------- 不变量


def test_supported_claim_requires_evidence() -> None:
    with pytest.raises(InvalidValueError):
        claim(verification=ClaimVerification.SUPPORTED, evidence=())


def test_partially_supported_claim_requires_evidence() -> None:
    with pytest.raises(InvalidValueError):
        claim(verification=ClaimVerification.PARTIALLY_SUPPORTED, evidence=())


def test_unsupported_claim_needs_no_evidence() -> None:
    assert claim(verification=ClaimVerification.UNSUPPORTED, evidence=()).claim_id == "c1"


def test_empty_claim_id_is_rejected() -> None:
    with pytest.raises(InvalidValueError):
        claim(claim_id="")


# --------------------------------------------------------------------- 敏感性


def test_sensitivity_within_limit_is_allowed() -> None:
    decision = OutputPolicy().evaluate(
        claims=(claim(),),
        scope=DisclosureScope.CURRENT_CONVERSATION,
        sensitivity=Sensitivity.PRIVATE,
    )

    assert decision.allowed is True
    assert decision.decision is DisclosureDecision.ALLOW


def test_sensitivity_beyond_limit_blocks() -> None:
    decision = OutputPolicy().evaluate(
        claims=(),
        scope=DisclosureScope.TENANT_PUBLIC,
        sensitivity=Sensitivity.INTERNAL,
    )

    assert decision.allowed is False
    assert decision.decision is DisclosureDecision.BLOCK
    assert decision.reasons == ("sensitivity_exceeds_scope:internal>public",)


def test_secret_never_leaves_conversation() -> None:
    decision = OutputPolicy().evaluate(
        claims=(),
        scope=DisclosureScope.CURRENT_WORKSPACE,
        sensitivity=Sensitivity.SECRET,
    )

    assert decision.decision is DisclosureDecision.BLOCK


# --------------------------------------------------------------------- 证据


def test_unsupported_claim_blocks_everything() -> None:
    decision = OutputPolicy().evaluate(
        claims=(claim("ok"), claim("bad", ClaimVerification.UNSUPPORTED, ())),
        scope=DisclosureScope.CURRENT_CONVERSATION,
        sensitivity=Sensitivity.INTERNAL,
    )

    assert decision.allowed is False
    assert decision.decision is DisclosureDecision.BLOCK
    assert decision.blocked_claim_ids == ("bad",)


def test_partially_supported_is_redacted_by_default() -> None:
    decision = OutputPolicy().evaluate(
        claims=(claim("a", ClaimVerification.PARTIALLY_SUPPORTED), claim("b")),
        scope=DisclosureScope.CURRENT_CONVERSATION,
        sensitivity=Sensitivity.INTERNAL,
    )

    assert decision.allowed is False
    assert decision.decision is DisclosureDecision.REDACT
    assert decision.redacted_claim_ids == ("a",)


def test_partially_supported_allowed_when_configured() -> None:
    policy = OutputPolicy(allow_partially_supported=True)

    decision = policy.evaluate(
        claims=(claim("a", ClaimVerification.PARTIALLY_SUPPORTED),),
        scope=DisclosureScope.CURRENT_CONVERSATION,
        sensitivity=Sensitivity.INTERNAL,
    )

    assert decision.allowed is True


def test_not_required_claim_passes_without_evidence() -> None:
    decision = OutputPolicy().evaluate(
        claims=(claim("greeting", ClaimVerification.NOT_REQUIRED, ()),),
        scope=DisclosureScope.CURRENT_CONVERSATION,
        sensitivity=Sensitivity.INTERNAL,
    )

    assert decision.allowed is True


def test_no_claims_is_allowed() -> None:
    decision = OutputPolicy().evaluate(
        claims=(),
        scope=DisclosureScope.CURRENT_CONVERSATION,
        sensitivity=Sensitivity.PUBLIC,
    )

    assert decision.decision is DisclosureDecision.ALLOW


# --------------------------------------------------------------------- 顺序


def test_sensitivity_check_comes_before_claim_check() -> None:
    """敏感性越界时不暴露 claim 层面的信息（避免侧信道）。"""
    decision = OutputPolicy().evaluate(
        claims=(claim("bad", ClaimVerification.UNSUPPORTED, ()),),
        scope=DisclosureScope.TENANT_PUBLIC,
        sensitivity=Sensitivity.PRIVATE,
    )

    assert decision.blocked_claim_ids == ()
    assert decision.reasons[0].startswith("sensitivity_exceeds_scope")


def test_custom_scope_limits_override_defaults() -> None:
    policy = OutputPolicy(
        scope_limits={DisclosureScope.TENANT_PUBLIC: Sensitivity.PRIVATE},
    )

    decision = policy.evaluate(
        claims=(),
        scope=DisclosureScope.TENANT_PUBLIC,
        sensitivity=Sensitivity.PRIVATE,
    )

    assert decision.allowed is True
