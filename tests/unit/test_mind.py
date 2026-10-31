"""心智状态的领域测试：衰减、边界、可重放。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.domain.mind import (
    AROUSAL_HALF_LIFE,
    FAMILIARITY_GAIN,
    PATIENCE_HALF_LIFE,
    VALENCE_HALF_LIFE,
    Appraisal,
    Mood,
    Relationship,
    TimeBand,
    decay,
    feel,
    parse_appraisal,
    settle,
    time_band,
)
from nexus.shared.domain.errors import InvalidValueError

NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


class TestTimeBand:
    @pytest.mark.parametrize(
        ("utc_hour", "expected"),
        [
            (0, TimeBand.MORNING),  # 08:00 本地
            (3, TimeBand.MORNING),  # 11:00
            (4, TimeBand.AFTERNOON),  # 12:00
            (9, TimeBand.AFTERNOON),  # 17:00
            (10, TimeBand.EVENING),  # 18:00
            (14, TimeBand.EVENING),  # 22:00
            (15, TimeBand.LATE_NIGHT),  # 23:00
            (16, TimeBand.LATE_NIGHT),  # 00:00
            (20, TimeBand.LATE_NIGHT),  # 04:00
        ],
    )
    def test_bands(self, utc_hour: int, expected: TimeBand) -> None:
        moment = datetime(2026, 11, 2, utc_hour, 0, tzinfo=UTC)
        assert time_band(moment) is expected

    def test_offset_is_respected(self) -> None:
        # 同一时刻，UTC 时区下是 20:00（晚间），UTC+8 下是次日 04:00（深夜）
        moment = datetime(2026, 11, 2, 20, 0, tzinfo=UTC)
        assert time_band(moment, utc_offset_hours=0) is TimeBand.EVENING
        assert time_band(moment) is TimeBand.LATE_NIGHT


class TestDecay:
    def test_half_life_halves_the_gap(self) -> None:
        assert decay(1.0, baseline=0.0, elapsed=VALENCE_HALF_LIFE, half_life=VALENCE_HALF_LIFE) == (
            pytest.approx(0.5)
        )

    def test_three_half_lives_almost_back_to_baseline(self) -> None:
        value = decay(1.0, baseline=0.0, elapsed=VALENCE_HALF_LIFE * 3, half_life=VALENCE_HALF_LIFE)
        assert value == pytest.approx(0.125)

    def test_no_elapsed_time_changes_nothing(self) -> None:
        assert decay(0.8, baseline=0.0, elapsed=timedelta(0), half_life=VALENCE_HALF_LIFE) == 0.8

    def test_moves_toward_baseline_not_toward_zero(self) -> None:
        # 基线是 0.7 时，一个 0.0 的耐心应该向上走
        value = decay(0.0, baseline=0.7, elapsed=VALENCE_HALF_LIFE, half_life=VALENCE_HALF_LIFE)
        assert value == pytest.approx(0.35)


class TestMood:
    def test_baseline_late_night_is_less_patient(self) -> None:
        assert (
            Mood.baseline(TimeBand.LATE_NIGHT).patience < Mood.baseline(TimeBand.MORNING).patience
        )

    def test_out_of_range_rejected(self) -> None:
        with pytest.raises(InvalidValueError):
            Mood(valence=1.5)
        with pytest.raises(InvalidValueError):
            Mood(patience=-0.1)

    def test_hurt_lowers_valence_and_patience(self) -> None:
        after = feel(Mood(), Appraisal.HURT)
        assert after.valence < 0
        assert after.patience < Mood().patience

    def test_repeated_hurt_accumulates_but_stays_bounded(self) -> None:
        mood = Mood()
        for _ in range(50):
            mood = feel(mood, Appraisal.HURT)
        assert mood.valence == pytest.approx(-1.0)
        assert mood.patience == pytest.approx(0.0)

    def test_settle_after_hours_returns_near_baseline(self) -> None:
        hurt = feel(Mood(), Appraisal.HURT)
        rested = settle(hurt, elapsed=timedelta(hours=24), band=TimeBand.AFTERNOON)
        assert abs(rested.valence) < 0.02
        assert rested.patience == pytest.approx(
            Mood.baseline(TimeBand.AFTERNOON).patience, abs=0.01
        )

    def test_settle_is_idempotent_with_zero_elapsed(self) -> None:
        mood = feel(Mood(), Appraisal.ANNOYED)
        assert settle(mood, elapsed=timedelta(0), band=TimeBand.AFTERNOON) == mood

    def test_explain_is_human_not_numeric(self) -> None:
        text = feel(feel(Mood(), Appraisal.HURT), Appraisal.ANNOYED).explain()
        assert "不太舒服" in text
        assert "烦" in text
        assert "0." not in text  # 绝不能把数字漏给用户看

    def test_mood_and_patience_move_independently(self) -> None:
        """心情好坏和耐心是两个维度：「被夸到烦」和「被气到烦」不是一回事。"""
        annoyed = feel(Mood(), Appraisal.ANNOYED)
        tired = feel(Mood(), Appraisal.TIRED)
        assert annoyed.patience < tired.patience
        assert tired.arousal < annoyed.arousal

    def test_explain_changes_after_two_provocations(self) -> None:
        """**这条是真模型探针抓出来的回归。**

        第一版增量太小，连续两轮挑衅之后注入给模型的文本一个字都没变，
        于是"她有情绪"这件事在 prompt 里根本不存在——四轮回复的差异全部
        来自对话内容。校准之后，两轮必须能换到不同的措辞。
        """
        baseline = Mood().explain()
        one = feel(Mood(), Appraisal.ANNOYED).explain()
        two = feel(feel(Mood(), Appraisal.ANNOYED), Appraisal.ANNOYED).explain()

        assert two != baseline
        assert two != one

    def test_explain_recovers_after_warm_turns(self) -> None:
        """被安慰之后必须回温，否则那不是情绪，是单向下滑。"""
        cooled = feel(feel(Mood(), Appraisal.HURT), Appraisal.ANNOYED)
        warmed = feel(feel(cooled, Appraisal.WARMED), Appraisal.WARMED)

        assert warmed.explain() != cooled.explain()
        assert warmed.valence > cooled.valence

    def test_one_apology_does_not_erase_two_provocations(self) -> None:
        """一句"我说冲了点"就把态度完全复原，那不是人，是开关。"""
        cooled = feel(feel(Mood(), Appraisal.HURT), Appraisal.ANNOYED)
        after_one = feel(cooled, Appraisal.WARMED)

        assert after_one.explain() != Mood().explain()
        assert after_one.patience < Mood().patience

    def test_settle_then_feel_is_replayable(self) -> None:
        # 可重放：同样的入参走两遍必须得到同一个值
        def run() -> Mood:
            mood = feel(Mood(valence=0.4, arousal=0.6, patience=0.5), Appraisal.ANNOYED)
            return settle(mood, elapsed=timedelta(hours=2), band=TimeBand.EVENING)

        assert run() == run()


class TestRelationship:
    def test_first_interaction_gains_full_step(self) -> None:
        after = Relationship().after_interaction(appraisal=Appraisal.NEUTRAL, now=NOW)
        assert after.familiarity == pytest.approx(FAMILIARITY_GAIN)
        assert after.interaction_count == 1

    def test_gain_diminishes(self) -> None:
        relationship = Relationship()
        gains: list[float] = []
        for _ in range(3):
            after = relationship.after_interaction(appraisal=Appraisal.NEUTRAL, now=NOW)
            gains.append(after.familiarity - relationship.familiarity)
            relationship = after
        assert gains[0] > gains[1] > gains[2]

    def test_hurt_cools_warmth(self) -> None:
        warm = Relationship(warmth=0.5)
        assert warm.after_interaction(appraisal=Appraisal.HURT, now=NOW).warmth < 0.5

    def test_warmth_decays_but_familiarity_does_not(self) -> None:
        relationship = Relationship(
            familiarity=0.6, warmth=0.8, interaction_count=10, last_interaction_at=NOW
        )
        later = relationship.settle(now=NOW + timedelta(days=7))
        assert later.warmth == pytest.approx(0.4)
        assert later.familiarity == 0.6

    def test_never_interacted_settle_is_noop(self) -> None:
        assert Relationship().settle(now=NOW) == Relationship()

    def test_explain_starts_from_first_meeting(self) -> None:
        assert Relationship().explain() == "第一次说话"

    def test_explain_mentions_recent_friction(self) -> None:
        relationship = Relationship(familiarity=0.5, warmth=-0.5, interaction_count=5)
        assert "不愉快" in relationship.explain()


class TestParseAppraisal:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("pleased", Appraisal.PLEASED),
            ("  HURT ", Appraisal.HURT),
            ("annoyed", Appraisal.ANNOYED),
        ],
    )
    def test_known_labels(self, raw: str, expected: Appraisal) -> None:
        assert parse_appraisal(raw) is expected

    @pytest.mark.parametrize("raw", [None, "", "very sad", 42, ["hurt"]])
    def test_unknown_falls_back_to_neutral(self, raw: object) -> None:
        assert parse_appraisal(raw) is Appraisal.NEUTRAL


def test_arousal_half_life_is_shorter_than_valence() -> None:
    # 兴奋/焦躁散得比心情好坏快，这是"情绪反应"和"心情底色"的差别
    assert AROUSAL_HALF_LIFE < VALENCE_HALF_LIFE


def test_patience_recovers_fastest() -> None:
    """耐心是短期资源（和"心情底色"不是一回事）：一个人给的气，不该让她
    对所有人凶一个小时以上。这条是跨人污染的唯一防线。"""
    assert PATIENCE_HALF_LIFE < AROUSAL_HALF_LIFE
    assert timedelta(hours=2) >= PATIENCE_HALF_LIFE


def test_patience_is_mostly_back_after_three_hours() -> None:
    hurt = feel(Mood(), Appraisal.HURT)
    baseline = Mood.baseline(TimeBand.AFTERNOON).patience
    rested = settle(hurt, elapsed=timedelta(hours=3), band=TimeBand.AFTERNOON)

    # 两个小时半衰期 = 走完两轮，至少恢复 3/4
    assert abs(rested.patience - baseline) < (baseline - hurt.patience) * 0.3
