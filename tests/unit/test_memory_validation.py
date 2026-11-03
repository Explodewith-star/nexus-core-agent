from __future__ import annotations

from datetime import UTC, datetime

import pytest

from nexus.modules.knowledge.domain.memory import (
    MemoryCandidate,
    SourceKind,
    TrustLevel,
)
from nexus.modules.knowledge.domain.validation import (
    MemoryValidator,
    ValidationConfig,
    ValidationReason,
    ValidationStatus,
)
from nexus.shared.domain.sensitivity import Sensitivity

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)


def candidate(**overrides: object) -> MemoryCandidate:
    base: dict[str, object] = {
        "candidate_id": "c1",
        "subject_identity_id": "p-alice",
        "predicate": "likes",
        "value": "喝茶",
        "source_kind": SourceKind.MESSAGE,
        "trust_level": TrustLevel.L2_SELF_STATEMENT,
        "occurred_at": NOW,
        "source_message_id": "msg:1",
        "stated_by_identity_id": "p-alice",
        "text_snippet": "我喜欢喝茶",
        "source_ref": "msg:1",
    }
    base.update(overrides)
    return MemoryCandidate(**base)  # type: ignore[arg-type]


VALIDATOR = MemoryValidator()


# --------------------------------------------------------------------- 接受


def test_self_statement_is_accepted() -> None:
    result = VALIDATOR.validate(candidate())

    assert result.status is ValidationStatus.ACCEPTED
    assert result.accepted is True
    assert result.reasons == ()


def test_admin_config_is_accepted() -> None:
    result = VALIDATOR.validate(
        candidate(
            trust_level=TrustLevel.L1_ADMIN,
            source_kind=SourceKind.ADMIN_CONFIG,
            stated_by_identity_id=None,
        )
    )

    assert result.accepted is True


# --------------------------------------------------------------------- L5 永不成为事实


def test_model_inference_is_rejected() -> None:
    result = VALIDATOR.validate(
        candidate(
            trust_level=TrustLevel.L5_MODEL_INFERENCE,
            source_kind=SourceKind.MODEL_INFERENCE,
        )
    )

    assert result.status is ValidationStatus.REJECTED
    assert result.reasons == (ValidationReason.MODEL_INFERENCE_NEVER_FACT,)


def test_l5_rejection_takes_precedence_over_other_rules() -> None:
    result = VALIDATOR.validate(
        candidate(
            trust_level=TrustLevel.L5_MODEL_INFERENCE,
            source_kind=SourceKind.MODEL_INFERENCE,
            sensitivity=Sensitivity.SECRET,
            text_snippet="他不喜欢喝茶",
        )
    )

    assert result.reasons == (ValidationReason.MODEL_INFERENCE_NEVER_FACT,)


# --------------------------------------------------------------------- 敏感性


def test_secret_is_rejected_by_default() -> None:
    result = VALIDATOR.validate(candidate(sensitivity=Sensitivity.SECRET))

    assert result.reasons == (ValidationReason.SECRET_SENSITIVITY,)


def test_secret_allowed_when_configured() -> None:
    validator = MemoryValidator(ValidationConfig(secret_blocks_memory=False))

    assert validator.validate(candidate(sensitivity=Sensitivity.SECRET)).accepted is True


def test_private_is_accepted() -> None:
    assert VALIDATOR.validate(candidate(sensitivity=Sensitivity.PRIVATE)).accepted is True


def test_explicit_dislike_is_not_mistaken_for_a_rejected_negation() -> None:
    result = VALIDATOR.validate(
        candidate(
            predicate="dislike",
            value="香菜",
            text_snippet="我不喜欢香菜",
        )
    )

    assert result.accepted is True


def test_dislike_without_an_explicit_preference_is_rejected() -> None:
    result = VALIDATOR.validate(
        candidate(
            predicate="dislike",
            value="香菜",
            text_snippet="我觉得香菜一般",
        )
    )

    assert result.reasons == (ValidationReason.EXPLICIT_PREFERENCE_MISSING,)


# --------------------------------------------------------------------- 自我陈述


def test_self_statement_about_other_is_rejected() -> None:
    result = VALIDATOR.validate(
        candidate(subject_identity_id="p-bob", stated_by_identity_id="p-alice")
    )

    assert result.reasons == (ValidationReason.SELF_STATEMENT_MISMATCH,)


def test_self_statement_without_speaker_is_rejected() -> None:
    result = VALIDATOR.validate(candidate(stated_by_identity_id=None))

    assert result.reasons == (ValidationReason.SELF_STATEMENT_MISMATCH,)


# --------------------------------------------------------------------- 否定


@pytest.mark.parametrize(
    "snippet",
    ["我不喜欢喝茶", "他并不住在这里", "从来没有去过", "这个不适合我"],
)
def test_negation_is_rejected(snippet: str) -> None:
    result = VALIDATOR.validate(candidate(text_snippet=snippet))

    assert result.reasons == (ValidationReason.NEGATION_DETECTED,)


def test_negation_markers_are_configurable() -> None:
    validator = MemoryValidator(ValidationConfig(negation_markers=("绝不",)))

    assert validator.validate(candidate(text_snippet="我不喜欢喝茶")).accepted is True
    assert validator.validate(candidate(text_snippet="我绝不喝茶")).reasons == (
        ValidationReason.NEGATION_DETECTED,
    )


# --------------------------------------------------------------------- 来源自洽


def test_message_trust_with_mismatched_source_is_rejected() -> None:
    result = VALIDATOR.validate(candidate(source_kind=SourceKind.DOCUMENT))

    assert result.reasons == (ValidationReason.SOURCE_TRUST_MISMATCH,)


def test_admin_trust_requires_admin_source() -> None:
    result = VALIDATOR.validate(
        candidate(trust_level=TrustLevel.L1_ADMIN, source_kind=SourceKind.MESSAGE)
    )

    assert result.reasons == (ValidationReason.SOURCE_TRUST_MISMATCH,)


def test_public_event_accepts_document_source() -> None:
    result = VALIDATOR.validate(
        candidate(
            trust_level=TrustLevel.L3_PUBLIC_EVENT,
            source_kind=SourceKind.DOCUMENT,
            stated_by_identity_id=None,
        )
    )

    assert result.accepted is True


# --------------------------------------------------------------------- L4 待审


def test_third_party_needs_review_not_rejection() -> None:
    result = VALIDATOR.validate(
        candidate(
            trust_level=TrustLevel.L4_THIRD_PARTY,
            subject_identity_id="p-bob",
            stated_by_identity_id="p-alice",
            text_snippet="老张喜欢喝茶",
        )
    )

    assert result.status is ValidationStatus.NEEDS_REVIEW
    assert result.needs_review is True
    assert result.accepted is False
    assert result.reasons == (ValidationReason.THIRD_PARTY_NEEDS_REVIEW,)


# --------------------------------------------------------------------- 配置


def test_empty_negation_markers_are_rejected() -> None:
    from nexus.shared.domain.errors import InvalidValueError

    with pytest.raises(InvalidValueError):
        ValidationConfig(negation_markers=())
