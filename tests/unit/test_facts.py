from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.knowledge.application.conversation_memory import ConversationMemory
from nexus.modules.knowledge.domain.facts import FactLedger, FactRecord, FactStatus
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.domain.sensitivity import Sensitivity

T0 = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
LATER = T0 + timedelta(days=30)


class ProfileIdentity:
    async def resolve(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        display_name: str | None = None,
    ) -> str:
        return "p-alice"


class ProfileFacts:
    async def load_ledger(self, *, tenant_id: str, subject_identity_id: str) -> FactLedger:
        return FactLedger(
            facts=(
                record(source_message_id="m1"),
                record(
                    fact_id="f2", predicate="favorite_food", value="火锅", source_message_id="m2"
                ),
            )
        )

    async def save(
        self,
        *,
        tenant_id: str,
        workspace_id: str | None,
        records: Sequence[FactRecord],
    ) -> None:
        raise AssertionError("Read-only profile rendering must not save facts")

    async def source_invalidated(self, *, tenant_id: str, source_message_id: str) -> bool:
        return False

    async def is_correction_message(self, *, tenant_id: str, message_id: str) -> bool:
        return False

    async def invalidate_source(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        source_message_id: str,
        correction_message_id: str | None,
        reason_code: str,
        at: datetime,
    ) -> int:
        raise AssertionError("Read-only profile rendering must not invalidate sources")


async def test_group_profile_and_evidence_have_identical_disclosure_scope() -> None:
    memory = ConversationMemory(identity=ProfileIdentity(), facts=ProfileFacts())
    rendered = await memory.describe(
        tenant_id="t1",
        channel_type="wechat",
        channel_instance_id="i1",
        channel_user_id="u1",
        seen_at=T0,
        include_sensitive=False,
    )
    evidence = await memory.evidence(
        tenant_id="t1",
        channel_type="wechat",
        channel_instance_id="i1",
        channel_user_id="u1",
        seen_at=T0,
        include_sensitive=False,
    )
    assert "北京" not in rendered
    assert "北京" not in " ".join(text for _, text in evidence)
    assert {ref for ref, _ in evidence} == {"fact:f2"}


async def test_memory_source_snapshot_matches_facts_visible_in_prompt() -> None:
    memory = ConversationMemory(identity=ProfileIdentity(), facts=ProfileFacts())
    source_by_ref = {"fact:f1": "m1", "fact:f2": "m2"}

    for include_sensitive in (True, False):
        evidence = await memory.evidence(
            tenant_id="t1",
            channel_type="wechat",
            channel_instance_id="i1",
            channel_user_id="u1",
            seen_at=T0,
            include_sensitive=include_sensitive,
        )
        source_ids = await memory.source_message_ids(
            tenant_id="t1",
            channel_type="wechat",
            channel_instance_id="i1",
            channel_user_id="u1",
            seen_at=T0,
            include_sensitive=include_sensitive,
        )

        assert set(source_ids) == {source_by_ref[ref] for ref, _ in evidence}


def record(**overrides: object) -> FactRecord:
    base: dict[str, object] = {
        "fact_id": "f1",
        "subject_identity_id": "p-alice",
        "predicate": "city",
        "value": "北京",
        "status": FactStatus.ACTIVE,
        "valid_from": T0,
        "source_candidate_id": "c1",
    }
    base.update(overrides)
    return FactRecord(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------------- 不变量


def test_active_fact_must_not_have_valid_to() -> None:
    with pytest.raises(InvalidValueError):
        record(valid_to=LATER)


def test_superseded_fact_requires_valid_to_and_successor() -> None:
    with pytest.raises(InvalidValueError):
        record(status=FactStatus.SUPERSEDED, valid_to=LATER)

    with pytest.raises(InvalidValueError):
        record(status=FactStatus.SUPERSEDED, valid_to=LATER, superseded_by_id=None)


def test_valid_to_must_be_after_valid_from() -> None:
    with pytest.raises(InvalidValueError):
        record(valid_from=LATER, valid_to=T0)


def test_confidence_range_is_enforced() -> None:
    with pytest.raises(InvalidValueError):
        record(confidence=1.5)


def test_empty_fact_id_is_rejected() -> None:
    with pytest.raises(InvalidValueError):
        record(fact_id="")


# --------------------------------------------------------------------- 发布


def test_publish_adds_active_fact() -> None:
    ledger = FactLedger().publish(record())

    assert ledger.active("p-alice", "city") is not None
    assert ledger.active("p-alice", "city").value == "北京"  # type: ignore[union-attr]


def test_publish_rejects_second_active_for_same_key() -> None:
    ledger = FactLedger().publish(record())

    with pytest.raises(InvalidValueError):
        ledger.publish(record(fact_id="f2", value="上海"))


def test_publish_allows_different_predicates() -> None:
    ledger = (
        FactLedger()
        .publish(record())
        .publish(record(fact_id="f2", predicate="language", value="中文"))
    )

    assert ledger.active("p-alice", "city") is not None
    assert ledger.active("p-alice", "language") is not None


def test_publish_allows_same_predicate_for_different_subjects() -> None:
    ledger = (
        FactLedger()
        .publish(record())
        .publish(record(fact_id="f2", subject_identity_id="p-bob", value="上海"))
    )

    assert ledger.active("p-alice", "city") is not None
    assert ledger.active("p-bob", "city") is not None


def test_ledger_rejects_duplicate_active_keys_at_construction() -> None:
    with pytest.raises(InvalidValueError):
        FactLedger(facts=(record(), record(fact_id="f2")))


def test_ledger_rejects_duplicate_fact_ids() -> None:
    with pytest.raises(InvalidValueError):
        FactLedger(
            facts=(
                record(),
                record(fact_id="f1", predicate="language"),
            )
        )


def test_publish_rejects_non_active_record() -> None:
    with pytest.raises(InvalidValueError):
        FactLedger().publish(record(status=FactStatus.RETRACTED, valid_to=LATER))


# --------------------------------------------------------------------- 取代


def test_supersede_keeps_old_and_marks_valid_to() -> None:
    ledger = FactLedger().publish(record())

    updated = ledger.supersede(
        new_fact_id="f2",
        subject_identity_id="p-alice",
        predicate="city",
        value="上海",
        effective_at=LATER,
        source_candidate_id="c2",
    )

    active = updated.active("p-alice", "city")
    assert active is not None
    assert active.value == "上海"
    assert active.supersedes_id == "f1"

    history = updated.history("p-alice", "city")
    assert len(history) == 2
    old = next(item for item in history if item.fact_id == "f1")
    assert old.status is FactStatus.SUPERSEDED
    assert old.valid_to == LATER
    assert old.superseded_by_id == "f2"


def test_supersede_requires_existing_active() -> None:
    with pytest.raises(InvalidValueError):
        FactLedger().supersede(
            new_fact_id="f2",
            subject_identity_id="p-alice",
            predicate="city",
            value="上海",
            effective_at=LATER,
            source_candidate_id="c2",
        )


def test_supersede_with_explicit_recorded_at() -> None:
    recorded = LATER + timedelta(days=1)
    ledger = (
        FactLedger()
        .publish(record())
        .supersede(
            new_fact_id="f2",
            subject_identity_id="p-alice",
            predicate="city",
            value="上海",
            effective_at=LATER,
            recorded_at=recorded,
            source_candidate_id="c2",
        )
    )

    old = next(item for item in ledger.history("p-alice", "city") if item.fact_id == "f1")
    assert old.valid_to == recorded


def test_history_is_sorted_by_valid_from() -> None:
    ledger = (
        FactLedger()
        .publish(record())
        .supersede(
            new_fact_id="f2",
            subject_identity_id="p-alice",
            predicate="city",
            value="上海",
            effective_at=LATER,
            source_candidate_id="c2",
        )
    )

    history = ledger.history("p-alice", "city")
    assert [item.value for item in history] == ["北京", "上海"]


def test_supersede_carries_sensitivity() -> None:
    ledger = (
        FactLedger()
        .publish(record())
        .supersede(
            new_fact_id="f2",
            subject_identity_id="p-alice",
            predicate="city",
            value="上海",
            effective_at=LATER,
            source_candidate_id="c2",
            sensitivity=Sensitivity.PRIVATE,
        )
    )

    active = ledger.active("p-alice", "city")
    assert active is not None
    assert active.sensitivity is Sensitivity.PRIVATE


# --------------------------------------------------------------------- 撤回


def test_retract_marks_status_and_valid_to() -> None:
    ledger = FactLedger().publish(record())

    updated = ledger.retract("f1", at=LATER)

    assert updated.active("p-alice", "city") is None
    retired = updated.facts[0]
    assert retired.status is FactStatus.RETRACTED
    assert retired.valid_to == LATER


def test_retract_unknown_fact_is_rejected() -> None:
    with pytest.raises(InvalidValueError):
        FactLedger().publish(record()).retract("nope", at=LATER)


def test_retract_superseded_fact_is_rejected() -> None:
    ledger = (
        FactLedger()
        .publish(record())
        .supersede(
            new_fact_id="f2",
            subject_identity_id="p-alice",
            predicate="city",
            value="上海",
            effective_at=LATER,
            source_candidate_id="c2",
        )
    )

    with pytest.raises(InvalidValueError):
        ledger.retract("f1", at=LATER)


def test_retract_preserves_existing_valid_to() -> None:
    ledger = FactLedger(facts=(record(status=FactStatus.RETRACTED, valid_to=LATER),))

    retired = ledger.facts[0]
    assert retired.valid_to == LATER


def test_ledger_is_immutable() -> None:
    ledger = FactLedger()
    ledger.publish(record())

    assert ledger.facts == ()
