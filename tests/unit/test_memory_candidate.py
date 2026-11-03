from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.knowledge.domain.memory import (
    MemoryCandidate,
    SourceKind,
    TrustLevel,
)
from nexus.shared.domain.errors import InvalidValueError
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


# --------------------------------------------------------------------- 信任等级


def test_trust_levels_that_can_assert_fact() -> None:
    assert TrustLevel.L0_SYSTEM.can_assert_fact is True
    assert TrustLevel.L1_ADMIN.can_assert_fact is True
    assert TrustLevel.L2_SELF_STATEMENT.can_assert_fact is True
    assert TrustLevel.L3_PUBLIC_EVENT.can_assert_fact is False
    assert TrustLevel.L4_THIRD_PARTY.can_assert_fact is False
    assert TrustLevel.L5_MODEL_INFERENCE.can_assert_fact is False


def test_only_l4_requires_review() -> None:
    assert [level for level in TrustLevel if level.requires_review] == [TrustLevel.L4_THIRD_PARTY]


def test_only_l5_never_becomes_fact() -> None:
    assert [level for level in TrustLevel if level.never_fact] == [TrustLevel.L5_MODEL_INFERENCE]


# --------------------------------------------------------------------- 候选不变量


def test_empty_predicate_is_rejected() -> None:
    with pytest.raises(InvalidValueError):
        candidate(predicate="")


def test_blank_value_is_rejected() -> None:
    with pytest.raises(InvalidValueError):
        candidate(value="   ")


def test_about_speaker_detection() -> None:
    assert candidate().is_about_speaker is True
    assert candidate(subject_identity_id="p-bob").is_about_speaker is False


def test_third_party_claim_detection() -> None:
    other = candidate(subject_identity_id="p-bob", stated_by_identity_id="p-alice")

    assert other.is_third_party_claim is True
    assert candidate().is_third_party_claim is False


def test_unknown_speaker_is_not_third_party() -> None:
    anonymous = candidate(stated_by_identity_id=None, subject_identity_id="p-bob")

    assert anonymous.is_third_party_claim is False


# --------------------------------------------------------------------- 默认值


def test_default_sensitivity_is_internal() -> None:
    assert candidate().sensitivity is Sensitivity.INTERNAL


def test_occurred_at_is_preserved() -> None:
    later = NOW + timedelta(hours=1)

    assert candidate(occurred_at=later).occurred_at == later
