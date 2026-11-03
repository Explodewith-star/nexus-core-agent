from __future__ import annotations

import pytest

from nexus.modules.knowledge.domain.forget import (
    DEFAULT_TARGETS,
    ForgetRequest,
    ForgetTarget,
)
from nexus.modules.knowledge.infrastructure.repositories import _targets_from
from nexus.shared.domain.errors import InvalidValueError


def test_default_request_covers_all_targets() -> None:
    request = ForgetRequest(subject_identity_id="p-alice")

    assert request.covers_all_defaults is True
    assert request.missing_targets == ()


def test_missing_targets_are_reported() -> None:
    request = ForgetRequest(
        subject_identity_id="p-alice",
        targets=DEFAULT_TARGETS - {ForgetTarget.VECTOR_INDEX, ForgetTarget.CACHE},
    )

    assert request.covers_all_defaults is False
    assert set(request.missing_targets) == {
        ForgetTarget.VECTOR_INDEX,
        ForgetTarget.CACHE,
    }


def test_audit_note_cannot_be_forgotten() -> None:
    with pytest.raises(InvalidValueError):
        ForgetRequest(
            subject_identity_id="p-alice",
            targets=DEFAULT_TARGETS | {ForgetTarget.AUDIT_NOTE},
        )


def test_empty_targets_are_rejected() -> None:
    with pytest.raises(InvalidValueError):
        ForgetRequest(subject_identity_id="p-alice", targets=frozenset())


def test_empty_subject_is_rejected() -> None:
    with pytest.raises(InvalidValueError):
        ForgetRequest(subject_identity_id="")


def test_empty_predicates_means_all() -> None:
    request = ForgetRequest(subject_identity_id="p-alice")

    assert request.applies_to("city") is True
    assert request.applies_to("anything") is True


def test_predicate_filter_limits_scope() -> None:
    request = ForgetRequest(subject_identity_id="p-alice", predicates=("city",))

    assert request.applies_to("city") is True
    assert request.applies_to("language") is False


def test_every_forget_target_is_reachable_from_defaults() -> None:
    """新增目标后必须明确它是否属于默认清理范围。"""
    assert set(ForgetTarget) - DEFAULT_TARGETS == {ForgetTarget.AUDIT_NOTE}


def test_legacy_forget_requests_include_new_commitment_target() -> None:
    old_targets = sorted(
        item.value for item in DEFAULT_TARGETS if item is not ForgetTarget.COMMITMENT
    )

    assert ForgetTarget.COMMITMENT in _targets_from(old_targets)
