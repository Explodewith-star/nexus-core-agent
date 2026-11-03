"""心智状态的领域测试：有界、习惯化、衰减、表达策略、可重放。

第二阶段把「心情 += 增量」换成了「心情朝目标点做指数移动平均」，这个文件里
最重要的几条断言就是在守这件事——**心情必须结构上有界**，因为 2026-10-31
真机实测出现过 `(-1.0, 1.0, 0.0)` 三维全部打穿的场面。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.domain.mind import (
    APPRAISAL_TARGETS,
    AROUSAL_HALF_LIFE,
    ATTITUDE_HALF_LIFE,
    COPING_BRIEF_THRESHOLD,
    COPING_GUIDANCE,
    COPING_PLAYFUL_THRESHOLD,
    COPING_TEASE_THRESHOLD,
    FAMILIARITY_GAIN,
    HABITUATION_FACTORS,
    HABITUATION_RESET,
    PATIENCE_HALF_LIFE,
    STONEWALL_DURATION,
    VALENCE_HALF_LIFE,
    WARMTH_HALF_LIFE,
    Appraisal,
    CopingStyle,
    Habituation,
    Mood,
    Relationship,
    TimeBand,
    absorb,
    count_hostility,
    decay,
    decide_coping,
    parse_appraisal,
    settle,
    severity,
    target_mood,
    time_band,
)
from nexus.shared.domain.errors import InvalidValueError

NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


class TestTimeBand:
    @pytest.mark.parametrize(
        ("utc_hour", "expected"),
        [
            (0, TimeBand.MORNING),
            (3, TimeBand.MORNING),
            (4, TimeBand.AFTERNOON),
            (9, TimeBand.AFTERNOON),
            (10, TimeBand.EVENING),
            (14, TimeBand.EVENING),
            (15, TimeBand.LATE_NIGHT),
            (16, TimeBand.LATE_NIGHT),
        ],
    )
    def test_bands(self, utc_hour: int, expected: TimeBand) -> None:
        moment = datetime(2026, 11, 2, utc_hour, 0, tzinfo=UTC)
        assert time_band(moment) is expected

    def test_offset_is_respected(self) -> None:
        moment = datetime(2026, 11, 2, 20, 0, tzinfo=UTC)
        assert time_band(moment, utc_offset_hours=0) is TimeBand.EVENING
        assert time_band(moment) is TimeBand.LATE_NIGHT

    @pytest.mark.parametrize(
        ("local_text", "expected"),
        [
            ("2026-11-02T00:02:00+08:00", TimeBand.LATE_NIGHT),
            ("2026-11-02T05:59:00+08:00", TimeBand.LATE_NIGHT),
            ("2026-11-02T06:00:00+08:00", TimeBand.MORNING),
            ("2026-11-02T12:00:00+08:00", TimeBand.AFTERNOON),
            ("2026-11-02T18:00:00+08:00", TimeBand.EVENING),
            ("2026-11-02T23:00:00+08:00", TimeBand.LATE_NIGHT),
        ],
    )
    def test_same_instant_has_same_band_regardless_of_input_timezone(
        self, local_text: str, expected: TimeBand
    ) -> None:
        local = datetime.fromisoformat(local_text)
        assert time_band(local) is expected
        assert time_band(local.astimezone(UTC)) is expected

    def test_fractional_offset_keeps_minutes_at_band_boundary(self) -> None:
        moment = datetime.fromisoformat("2026-11-02T00:45:00+00:00")
        assert time_band(moment, utc_offset_hours=5.5) is TimeBand.MORNING


class TestDecay:
    def test_half_life_halves_the_gap(self) -> None:
        value = decay(1.0, baseline=0.0, elapsed=VALENCE_HALF_LIFE, half_life=VALENCE_HALF_LIFE)
        assert value == pytest.approx(0.5)

    def test_no_elapsed_time_changes_nothing(self) -> None:
        assert decay(0.8, baseline=0.0, elapsed=timedelta(0), half_life=VALENCE_HALF_LIFE) == 0.8

    def test_moves_toward_baseline_not_toward_zero(self) -> None:
        value = decay(0.0, baseline=0.7, elapsed=VALENCE_HALF_LIFE, half_life=VALENCE_HALF_LIFE)
        assert value == pytest.approx(0.35)


class TestMoodBounds:
    def test_baseline_late_night_is_less_patient(self) -> None:
        assert (
            Mood.baseline(TimeBand.LATE_NIGHT).patience < Mood.baseline(TimeBand.MORNING).patience
        )

    def test_out_of_range_rejected(self) -> None:
        with pytest.raises(InvalidValueError):
            Mood(valence=1.5)
        with pytest.raises(InvalidValueError):
            Mood(patience=-0.1)


class TestAbsorb:
    def test_never_overshoots_the_target(self) -> None:
        """**这是第二阶段的核心断言。**

        线性累加时，同一个刺激重复 N 次必然打穿；指数移动平均只会趋近
        目标点。真机实测打穿到 -1.0 的那个 bug，从结构上不能重现。
        """
        mood = Mood()
        for _ in range(50):
            mood = absorb(mood, Appraisal.ANNOYED, band=TimeBand.AFTERNOON)

        target = target_mood(Appraisal.ANNOYED, TimeBand.AFTERNOON)
        assert mood.valence == pytest.approx(target.valence, abs=0.01)
        assert mood.valence > -0.5, "annoyed 无论多少次都不该把心情打到 -0.5 以下"

    def test_only_hurt_can_reach_very_low(self) -> None:
        mood = Mood()
        for _ in range(30):
            mood = absorb(mood, Appraisal.HURT, band=TimeBand.AFTERNOON)
        assert -1.0 < mood.valence < -0.6

    def test_single_message_does_not_flip_her(self) -> None:
        """一条消息只能走到目标的 45%。被说一句就翻脸的人不是脾气差，是不正常。"""
        after = absorb(Mood(), Appraisal.ANNOYED, band=TimeBand.AFTERNOON)
        target = target_mood(Appraisal.ANNOYED, TimeBand.AFTERNOON)
        assert target.valence < after.valence < 0

    def test_habituation_dampens_repeated_stimulus(self) -> None:
        """第 4 次同类挑衅的推进幅度必须明显小于第 1 次——「懒得跟你计较」。"""
        steps: list[float] = []
        mood = Mood()
        for streak in range(1, 5):
            habituation = Habituation(appraisal=Appraisal.ANNOYED, streak=streak, at=NOW)
            after = absorb(
                mood, Appraisal.ANNOYED, band=TimeBand.AFTERNOON, habituation=habituation
            )
            steps.append(abs(after.valence - mood.valence))
            mood = after

        assert steps[0] > steps[1] > steps[2] >= steps[3]
        assert steps[0] > steps[3] * 2

    def test_switching_appraisal_resets_habituation(self) -> None:
        habituation = Habituation(appraisal=Appraisal.ANNOYED, streak=3, at=NOW)
        changed = habituation.after(Appraisal.WARMED, now=NOW)
        assert changed.streak == 1
        assert changed.factor == 1.0

    def test_habituation_expires(self) -> None:
        habituation = Habituation(appraisal=Appraisal.ANNOYED, streak=3, at=NOW)
        later = NOW + HABITUATION_RESET + timedelta(minutes=1)
        assert habituation.after(Appraisal.ANNOYED, now=later).streak == 1

    def test_habituation_factor_is_monotone(self) -> None:
        factors = [
            Habituation(appraisal=Appraisal.ANNOYED, streak=n, at=NOW).factor for n in range(1, 8)
        ]
        assert factors[0] == HABITUATION_FACTORS[0]
        assert factors == sorted(factors, reverse=True)


class TestSettle:
    def test_settle_after_hours_returns_near_baseline(self) -> None:
        hurt = absorb(Mood(), Appraisal.HURT, band=TimeBand.AFTERNOON)
        rested = settle(hurt, elapsed=timedelta(hours=24), band=TimeBand.AFTERNOON)
        assert abs(rested.valence) < 0.02

    def test_settle_is_idempotent_with_zero_elapsed(self) -> None:
        mood = absorb(Mood(), Appraisal.ANNOYED, band=TimeBand.AFTERNOON)
        assert settle(mood, elapsed=timedelta(0), band=TimeBand.AFTERNOON) == mood

    def test_patience_recovers_fastest(self) -> None:
        """耐心是短期资源：一个人给的气，不该让她对所有人凶一小时以上。"""
        assert PATIENCE_HALF_LIFE < AROUSAL_HALF_LIFE < VALENCE_HALF_LIFE

    def test_settle_then_absorb_is_replayable(self) -> None:
        def run() -> Mood:
            mood = absorb(
                Mood(valence=0.4, arousal=0.6, patience=0.5),
                Appraisal.HURT,
                band=TimeBand.EVENING,
            )
            return settle(mood, elapsed=timedelta(hours=2), band=TimeBand.EVENING)

        assert run() == run()


class TestExplain:
    def test_is_human_not_numeric(self) -> None:
        mood = absorb(
            absorb(Mood(), Appraisal.HURT, band=TimeBand.AFTERNOON),
            Appraisal.ANNOYED,
            band=TimeBand.AFTERNOON,
        )
        text = mood.explain()
        assert "0." not in text
        assert "=" not in text

    def test_changes_after_two_provocations(self) -> None:
        """真机探针抓过的回归：两轮挑衅后注入文本必须变。"""
        baseline = Mood().explain()
        one = absorb(Mood(), Appraisal.ANNOYED, band=TimeBand.AFTERNOON).explain()
        two = absorb(
            absorb(Mood(), Appraisal.ANNOYED, band=TimeBand.AFTERNOON),
            Appraisal.ANNOYED,
            band=TimeBand.AFTERNOON,
        ).explain()
        assert two != baseline
        assert two != one

    def test_annoyed_never_reads_as_very_bad(self) -> None:
        """``annoyed`` 的渐近线读作「心里不太舒服」，「心情很差」留给真正的冒犯。"""
        mood = Mood()
        for _ in range(20):
            mood = absorb(mood, Appraisal.ANNOYED, band=TimeBand.AFTERNOON)
        assert "心情很差" not in mood.explain()
        assert "不太舒服" in mood.explain()


class TestSeverity:
    def test_attitude_dominates_mood(self) -> None:
        """心情差不会迁怒朋友：对这个人态度好时，全局心情差只贡献 30%。"""
        stranger_pain = severity(attitude=-0.8, mood_valence=0.0)
        bad_day_friend = severity(attitude=0.0, mood_valence=-0.8)
        assert stranger_pain > bad_day_friend

    def test_zero_when_nothing_negative(self) -> None:
        assert severity(attitude=0.5, mood_valence=0.5) == 0.0


class TestCoping:
    @pytest.mark.parametrize(
        ("value", "patience", "expected"),
        [
            (0.0, 0.7, CopingStyle.WARM),
            (COPING_TEASE_THRESHOLD, 0.7, CopingStyle.TEASE_BACK),
            (COPING_PLAYFUL_THRESHOLD, 0.4, CopingStyle.PLAYFUL_COMPLAINT),
            (COPING_BRIEF_THRESHOLD, 0.2, CopingStyle.BRIEF_RETORT),
            (1.0, 0.0, CopingStyle.STONEWALL),
        ],
    )
    def test_thresholds(self, value: float, patience: float, expected: CopingStyle) -> None:
        assert decide_coping(severity_value=value, patience=patience) is expected

    def test_playful_complaint_needs_low_patience(self) -> None:
        """心情不好但耐心还在时用调侃，不卖惨。"""
        assert (
            decide_coping(severity_value=COPING_PLAYFUL_THRESHOLD, patience=0.9)
            is CopingStyle.TEASE_BACK
        )

    def test_playful_complaint_guidance_does_not_prompt_crying(self) -> None:
        guidance = COPING_GUIDANCE[CopingStyle.PLAYFUL_COMPLAINT]

        assert "卖惨" in guidance
        assert "哭" not in guidance

    def test_hostility_forces_stonewall_without_bad_mood(self) -> None:
        """**「她心情差」和「对方在辱骂她」是两件事。**

        后者必须能在情绪还没崩的时候就被识别，所以判据里有一条独立的词表，
        不依赖情绪数值。
        """
        assert decide_coping(severity_value=0.0, patience=0.9, hostility=2) is CopingStyle.STONEWALL

    def test_single_hostile_word_is_not_enough(self) -> None:
        assert decide_coping(severity_value=0.0, patience=0.9, hostility=1) is CopingStyle.WARM


class TestHostility:
    @pytest.mark.parametrize("text", [None, "", "今天好累啊", "滚来滚去"])
    def test_benign_text_scores_zero(self, text: str | None) -> None:
        assert count_hostility(text) == 0

    def test_counts_distinct_markers(self) -> None:
        assert count_hostility("你这个傻逼，去死吧") >= 2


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

    def test_attitude_and_warmth_move_differently(self) -> None:
        """态度是「这会儿烦不烦你」，温度是「感情怎么样」。"""
        relationship = Relationship(warmth=0.3)
        after = relationship.after_interaction(appraisal=Appraisal.ANNOYED, now=NOW)
        assert after.attitude < 0
        assert after.warmth == pytest.approx(0.25)

    def test_attitude_decays_faster_than_warmth(self) -> None:
        assert ATTITUDE_HALF_LIFE * 10 < WARMTH_HALF_LIFE

    def test_explain_mentions_friction(self) -> None:
        relationship = Relationship(familiarity=0.5, warmth=0.0, attitude=-0.6, interaction_count=5)
        assert "不想理他" in relationship.explain(now=NOW)

    def test_one_apology_does_not_erase_long_friction(self) -> None:
        cooled = Relationship()
        for _ in range(3):
            cooled = cooled.after_interaction(appraisal=Appraisal.ANNOYED, now=NOW)
        after = cooled.after_interaction(appraisal=Appraisal.WARMED, now=NOW)
        assert after.attitude > cooled.attitude
        assert after.attitude < 0

    def test_goodwill_clears_stonewall(self) -> None:
        """道歉能提前解除冷落。**没有这条，stonewall 就是另一个死循环。**"""
        hostile = Relationship().after_interaction(appraisal=Appraisal.HURT, now=NOW, hostile=True)
        assert hostile.is_stonewalling(now=NOW)

        forgiven = hostile.after_interaction(appraisal=Appraisal.WARMED, now=NOW)
        assert not forgiven.is_stonewalling(now=NOW)

    def test_stonewall_expires(self) -> None:
        hostile = Relationship().after_interaction(appraisal=Appraisal.HURT, now=NOW, hostile=True)
        assert hostile.is_stonewalling(now=NOW + STONEWALL_DURATION - timedelta(minutes=1))
        assert not hostile.is_stonewalling(now=NOW + STONEWALL_DURATION + timedelta(minutes=1))

    def test_settle_clears_expired_stonewall(self) -> None:
        hostile = Relationship(
            interaction_count=1,
            last_interaction_at=NOW,
            stonewalled_until=NOW + STONEWALL_DURATION,
        )
        later = hostile.settle(now=NOW + STONEWALL_DURATION + timedelta(seconds=1))
        assert later.stonewalled_until is None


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


def test_every_appraisal_has_a_target() -> None:
    assert set(APPRAISAL_TARGETS) == set(Appraisal)
