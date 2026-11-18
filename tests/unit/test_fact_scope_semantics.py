"""事务事实的三级键与集合语义（F1/F2）。

真机上的缺陷长这样：用户说三次"不是刘练"，画像里那个错值删不掉。
因为集合型事实当时只能并集进一个字符串。下面每条都钉住“各自成行”。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.knowledge.application.extract_memory import (
    _apply,
    _RawCandidate,
    dedupe_for_apply,
)
from nexus.modules.knowledge.domain.facts import FactLedger, FactRecord, FactStatus
from nexus.modules.knowledge.domain.memory import MemoryCandidate, SourceKind, TrustLevel
from nexus.modules.knowledge.domain.taxonomy import Predicate, normalize_scope
from nexus.shared.domain.errors import InvalidValueError

NOW = datetime(2026, 11, 17, 14, 12, tzinfo=UTC)


def candidate(*, predicate: Predicate, scope: str, value: str) -> MemoryCandidate:
    return MemoryCandidate(
        candidate_id=f"c-{predicate.value}-{scope}-{value}",
        subject_identity_id="idn_1",
        predicate=predicate.value,
        scope=scope,
        value=value,
        source_kind=SourceKind.MESSAGE,
        trust_level=TrustLevel.L2_SELF_STATEMENT,
        occurred_at=NOW,
        source_message_id="m1",
        stated_by_identity_id="idn_1",
    )


class TestNormalizeScope:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [(" lol ", "英雄联盟"), ("撸啊撸", "英雄联盟"), ("永劫", "永劫无间")],
    )
    def test_synonyms_converge(self, raw: str, expected: str) -> None:
        # scope 是查询键：存成"lol"就会出现问"英雄联盟什么段位"查不出来。
        assert normalize_scope(raw) == expected

    def test_unknown_scope_is_kept_as_written(self) -> None:
        # 未命中就保留原写法，不让模型自己合并。
        assert normalize_scope("胡闹游戏") == "胡闹游戏"
        assert normalize_scope("   ") == ""


class TestDedupe:
    def test_set_values_stay_separate(self) -> None:
        # 两个招式 = 两条候选 = 两行事实，不能拼成"钩锁百裂、赶尸"。
        items = [
            _RawCandidate(
                predicate=Predicate.GAME_SKILL,
                value="钩锁百裂",
                snippet="",
                confidence=0.9,
                scope="永劫无间",
            ),
            _RawCandidate(
                predicate=Predicate.GAME_SKILL,
                value="赶尸",
                snippet="",
                confidence=0.9,
                scope="永劫无间",
            ),
        ]
        out = dedupe_for_apply(items)
        assert [item.value for item in out] == ["钩锁百裂", "赶尸"]

    def test_same_value_is_deduped(self) -> None:
        items = [
            _RawCandidate(
                predicate=Predicate.GAME_SKILL,
                value="钩锁百裂",
                snippet="",
                confidence=0.9,
                scope="永劫无间",
            ),
            _RawCandidate(
                predicate=Predicate.GAME_SKILL,
                value="钩锁百裂 ",
                snippet="",
                confidence=0.8,
                scope="永劫无间",
            ),
        ]
        assert len(dedupe_for_apply(items)) == 1

    def test_other_scope_is_not_merged(self) -> None:
        items = [
            _RawCandidate(
                predicate=Predicate.GAME_RANK,
                value="王者",
                snippet="",
                confidence=0.9,
                scope="英雄联盟",
            ),
            _RawCandidate(
                predicate=Predicate.GAME_RANK,
                value="无痕",
                snippet="",
                confidence=0.9,
                scope="永劫无间",
            ),
        ]
        # 标量但 scope 不同 → 两条都要保留（不是"同谓词取置信度最高"）。
        assert len(dedupe_for_apply(items)) == 2


class TestApply:
    def test_more_specific_value_retires_the_shorter_one(self) -> None:
        """同一（谓词 + scope）下，新值包含旧值时旧行退役。

        真机：同一件事存了四条（胡辣汤配油饼 / 小油条 / 油条泡胡辣汤 / 油条），
        渲染出来像她在数清单。只在新值**更具体**时退役，反过来不行。
        """
        ledger = FactLedger()
        ledger, _ = _apply(
            ledger,
            identity_id="idn_1",
            candidate=candidate(predicate=Predicate.FOOD_PREFERENCE, scope="口味", value="油条"),
            confidence=0.9,
            at=NOW,
        )
        ledger, changed = _apply(
            ledger,
            identity_id="idn_1",
            candidate=candidate(
                predicate=Predicate.FOOD_PREFERENCE, scope="口味", value="油条泡胡辣汤"
            ),
            confidence=0.9,
            at=NOW + timedelta(minutes=3),
        )
        active = ledger.active_all("idn_1", Predicate.FOOD_PREFERENCE.value)
        assert [fact.value for fact in active] == ["油条泡胡辣汤"]
        # 退役行必须一起返回，否则库里那条仍然是 ACTIVE。
        assert {fact.status for fact in changed} == {FactStatus.ACTIVE, FactStatus.SUPERSEDED}

    def test_less_specific_value_does_not_shrink_the_picture(self) -> None:
        ledger = FactLedger()
        ledger, _ = _apply(
            ledger,
            identity_id="idn_1",
            candidate=candidate(
                predicate=Predicate.FOOD_PREFERENCE, scope="口味", value="油条泡胡辣汤"
            ),
            confidence=0.9,
            at=NOW,
        )
        ledger, _ = _apply(
            ledger,
            identity_id="idn_1",
            candidate=candidate(predicate=Predicate.FOOD_PREFERENCE, scope="口味", value="油条"),
            confidence=0.9,
            at=NOW + timedelta(minutes=3),
        )
        active = ledger.active_all("idn_1", Predicate.FOOD_PREFERENCE.value)
        assert [fact.value for fact in active] == ["油条泡胡辣汤", "油条"]

    def test_two_games_two_rows(self) -> None:
        ledger = FactLedger()
        ledger, _ = _apply(
            ledger,
            identity_id="idn_1",
            candidate=candidate(predicate=Predicate.GAME_RANK, scope="英雄联盟", value="王者"),
            confidence=0.9,
            at=NOW,
        )
        ledger, _ = _apply(
            ledger,
            identity_id="idn_1",
            candidate=candidate(predicate=Predicate.GAME_RANK, scope="永劫无间", value="无痕"),
            confidence=0.9,
            at=NOW + timedelta(minutes=1),
        )
        assert len(ledger.active_all("idn_1", Predicate.GAME_RANK.value)) == 2

    def test_scalar_in_same_scope_supersedes(self) -> None:
        ledger = FactLedger()
        ledger, _ = _apply(
            ledger,
            identity_id="idn_1",
            candidate=candidate(predicate=Predicate.GAME_RANK, scope="永劫无间", value="无痕"),
            confidence=0.9,
            at=NOW,
        )
        ledger, _changed = _apply(
            ledger,
            identity_id="idn_1",
            candidate=candidate(predicate=Predicate.GAME_RANK, scope="永劫无间", value="银牌"),
            confidence=0.9,
            at=NOW + timedelta(minutes=5),
        )
        active = ledger.active_all("idn_1", Predicate.GAME_RANK.value)
        assert [fact.value for fact in active] == ["银牌"]
        assert any(fact.status is FactStatus.SUPERSEDED for fact in ledger.facts)

    def test_set_value_can_be_removed_without_touching_siblings(self) -> None:
        ledger = FactLedger()
        for value in ("钩锁百裂", "赶尸"):
            ledger, _ = _apply(
                ledger,
                identity_id="idn_1",
                candidate=candidate(predicate=Predicate.GAME_SKILL, scope="永劫无间", value=value),
                confidence=0.9,
                at=NOW,
            )
        target = next(fact for fact in ledger.facts if fact.value == "钩锁百裂")
        ledger = ledger.retract(target.fact_id, at=NOW + timedelta(days=1))
        assert [fact.value for fact in ledger.active_all("idn_1", Predicate.GAME_SKILL.value)] == [
            "赶尸"
        ]


def _record(fact_id: str, value: str) -> FactRecord:
    return FactRecord(
        fact_id=fact_id,
        subject_identity_id="idn_1",
        predicate=Predicate.GAME_SKILL.value,
        scope="永劫无间",
        value=value,
        status=FactStatus.ACTIVE,
        valid_from=NOW,
        source_candidate_id="c1",
    )


def test_ledger_allows_same_key_different_values_but_not_duplicates() -> None:
    FactLedger(facts=(_record("f1", "钩锁百裂"), _record("f2", "赶尸")))

    with pytest.raises(InvalidValueError):
        FactLedger(facts=(_record("f1", "赶尸"), _record("f2", "赶尸")))
