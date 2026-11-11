"""偏好领域层的单测：命中挑选、双重门槛、抽象词禁令、准入门槛。

这个文件里最重要的两条：

1. ``test_banned_abstract_topics`` —— 守三轮实测（P 系列文档 §0.1）的结论。
   抽象词一旦混进 topics，语义重心会从"火锅"漂到"泛生活话题"，
   真机症状是「她什么话题都插嘴」。
2. ``test_single_endorser_never_promotes`` —— 守防回音室的第一道闸门。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from nexus.modules.conversation.domain.preference import (
    ABSTRACT_TOPIC_BANNED,
    MAX_LEARNED_PREFERENCES,
    Preference,
    PreferenceKind,
    PreferenceState,
    admit_candidate,
    decide_interest,
    normalize_topic,
    pick_hit,
    render_hint,
    render_static,
)
from nexus.modules.conversation.infrastructure.preference import MATCHER_TOPIC_BUDGET
from nexus.shared.domain.errors import InvalidValueError

ROOT = Path(__file__).resolve().parents[2]
SEED_FILE = ROOT / "config" / "preferences" / "ds_whale.json"


def pref(
    pref_id: str = "hotpot",
    *,
    kind: PreferenceKind = PreferenceKind.LIKE,
    strength: float = 0.9,
    topics: tuple[str, ...] = ("火锅",),
) -> Preference:
    return Preference(
        pref_id=pref_id,
        kind=kind,
        strength=strength,
        topics=topics,
        statement="火锅是我的本命",
        behaviour="会往火锅上带",
        boundary="一轮最多带一次",
    )


class TestValidation:
    def test_rejects_out_of_range_strength(self) -> None:
        with pytest.raises(InvalidValueError):
            pref(strength=1.5)

    def test_rejects_empty_topics(self) -> None:
        with pytest.raises(InvalidValueError):
            pref(topics=())

    def test_rejects_empty_statement(self) -> None:
        with pytest.raises(InvalidValueError):
            Preference(
                pref_id="x", kind=PreferenceKind.LIKE, strength=0.5, topics=("a",), statement="  "
            )


class TestPickHit:
    def test_picks_the_strongest_weighted(self) -> None:
        """一条 0.9 强度拿 0.60 分，比 0.5 强度拿 0.62 分更该让她开口。"""
        preferences = (pref("a", strength=0.9), pref("b", strength=0.5))
        hit = pick_hit({"a": 0.60, "b": 0.62}, preferences)
        assert hit is not None
        assert hit.pref_id == "a"

    def test_unknown_ids_are_ignored(self) -> None:
        """得分里出现未知 id（比如刚被归档）不能崩，也不能被选中。"""
        hit = pick_hit({"ghost": 0.99}, (pref("a"),))
        assert hit is None

    def test_zero_scores_are_ignored(self) -> None:
        assert pick_hit({"a": 0.0}, (pref("a"),)) is None

    def test_empty_scores(self) -> None:
        assert pick_hit({}, (pref("a"),)) is None


class TestDecideInterest:
    def test_below_raw_threshold_is_rejected(self) -> None:
        preferences = (pref("a", strength=1.0),)
        hit = pick_hit({"a": 0.40}, preferences)
        assert decide_interest(hit, threshold=0.58) is False

    def test_above_threshold_but_weak_preference_is_rejected(self) -> None:
        """擦边相关但她其实不太在乎的东西，不该让她开口。"""
        preferences = (pref("weak", strength=0.3),)
        hit = pick_hit({"weak": 0.60}, preferences)
        assert decide_interest(hit, threshold=0.58, weight_threshold=0.30) is False

    def test_both_thresholds_pass(self) -> None:
        preferences = (pref("a", strength=0.9),)
        hit = pick_hit({"a": 0.70}, preferences)
        assert decide_interest(hit, threshold=0.58, weight_threshold=0.30) is True

    def test_none_hit(self) -> None:
        assert decide_interest(None, threshold=0.58) is False


class TestRender:
    def test_static_is_deterministic(self) -> None:
        """稳定前缀一变动缓存全灭，所以输出必须逐字稳定。"""
        preferences = (pref("a"),)
        assert render_static(preferences) == render_static(preferences)

    def test_static_splits_likes_and_dislikes(self) -> None:
        preferences = (
            pref("a", kind=PreferenceKind.LIKE),
            pref("b", kind=PreferenceKind.DISLIKE, strength=0.5),
        )
        text = render_static(preferences)
        assert "你喜欢的东西" in text
        assert "你不喜欢的" in text

    def test_static_empty_when_no_preferences(self) -> None:
        assert render_static(()) == ""

    def test_hint_includes_behaviour_and_boundary(self) -> None:
        preferences = (pref("a"),)
        hit = pick_hit({"a": 0.7}, preferences)
        assert hit is not None
        text = render_hint(hit, preferences)
        assert "会往火锅上带" in text
        assert "一轮最多带一次" in text

    def test_hint_for_dislike_says_it_is_a_trigger(self) -> None:
        preferences = (pref("a", kind=PreferenceKind.DISLIKE),)
        hit = pick_hit({"a": 0.7}, preferences)
        assert hit is not None
        assert "踩到你不喜欢" in render_hint(hit, preferences)

    def test_hint_never_leaks_numbers(self) -> None:
        preferences = (pref("a"),)
        hit = pick_hit({"a": 0.7123}, preferences)
        assert hit is not None
        text = render_hint(hit, preferences)
        assert "0.7" not in text


class TestNormalizeTopic:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("火锅", "火锅"), (" 火锅 ", "火锅"), ("火锅！", "火锅"), ("HotPot", "hotpot")],
    )
    def test_normalizes(self, raw: str, expected: str) -> None:
        assert normalize_topic(raw) == expected

    def test_does_not_merge_different_words(self) -> None:
        assert normalize_topic("火锅") != normalize_topic("火锅店")


class TestAdmitCandidate:
    def test_no_endorser_is_rejected(self) -> None:
        assert admit_candidate(endorsers=(), seen_count=3) is None

    def test_single_endorser_never_promotes(self) -> None:
        """**G2 的命门**：一个人重复推荐三次，只是他自己的爱好。"""
        assert admit_candidate(endorsers=("u1",), seen_count=3) is PreferenceState.CURIOUS

    def test_two_distinct_endorsers_promote(self) -> None:
        assert admit_candidate(endorsers=("u1", "u2"), seen_count=2) is PreferenceState.LIKE

    def test_same_person_twice_does_not_count_as_two(self) -> None:
        assert admit_candidate(endorsers=("u1", "u1"), seen_count=2) is PreferenceState.CURIOUS


def seed_payload() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(SEED_FILE.read_text(encoding="utf-8")))


class TestSeedFile:
    """种子文件本身的约束。配置是数据，但数据也会写错。"""

    @staticmethod
    def payload() -> dict[str, Any]:
        return seed_payload()

    def test_file_exists(self) -> None:
        assert SEED_FILE.is_file()

    def test_every_like_topic_is_concrete(self) -> None:
        """**抽象词禁令**：实测评测里正是「好吃」「探店」这类词把空档
        从 0.056 压到 0.012，真机症状是「她什么话题都插嘴」。

        判定用整词相等，不用子串包含——`小吃` 含 `吃` 但它是具体名词。
        只有 **likes** 有 topics：厌恶项走字面模式，见下一个用例。
        """
        payload = self.payload()
        for entry in payload["likes"]:
            assert entry.get("topics"), f"{entry['id']} 没有 topics"
            for topic in entry["topics"]:
                assert topic.strip(), entry["id"]
                assert topic not in ABSTRACT_TOPIC_BANNED, (
                    f"{entry['id']} 的 topic「{topic}」本身是抽象词"
                )
                # 单字 topic 对 embedding 没有区分度（"吃" vs "吃火锅"）
                assert len(topic) >= 2, f"{entry['id']} 的 topic「{topic}」太短"

    def test_seed_topics_fit_the_matcher_budget(self) -> None:
        """种子 topic 总数不能超过打分器的输入上限。

        **超了会被静默截断**：`EmbeddingPreferenceMatcher` 按偏好顺序扁平化后
        只取前 `MATCHER_TOPIC_BUDGET` 个，排在后面的偏好整条不参与打分。
        2026-11-11 加 `pets` 时实测踩到（53 > 40），pets 只剩前 8 个 topic 生效，
        日志一声不响，现象只是"这个偏好好像不太灵"。
        """
        payload = self.payload()
        total = sum(len(entry.get("topics") or ()) for entry in payload["likes"])
        assert total <= MATCHER_TOPIC_BUDGET, (
            f"种子 topic 共 {total} 个，超过打分器上限 {MATCHER_TOPIC_BUDGET} 会被静默截断"
        )

    def test_dislikes_use_literal_patterns_not_topics(self) -> None:
        """厌恶项必须走字面匹配。

        **这是真机实测逼出来的**：embedding 把「你在干嘛呢」判成 0.696 的
        「被问是不是 AI」、「这道题好难啊」判成 0.673 的「被当工具」——
        第二人称句子和"关于她的话"在向量空间里本来就近。厌恶项误炸的代价
        极高（她无缘无故翻脸），所以宁可措辞变化时漏掉。

        这个用例同时钉住"不要有人图省事把 topics 加回厌恶项"。
        """
        payload = self.payload()
        for entry in payload["dislikes"]:
            assert not entry.get("topics"), f"{entry['id']} 不该有 topics"
            assert entry.get("patterns"), f"{entry['id']} 没有 patterns"
            for pattern in entry["patterns"]:
                assert pattern.strip(), entry["id"]
                assert len(pattern) >= 2, f"{entry['id']} 的 pattern「{pattern}」太短"

    def test_ids_are_unique(self) -> None:
        payload = self.payload()
        ids = [entry["id"] for group in ("likes", "dislikes") for entry in payload[group]]
        assert len(ids) == len(set(ids))

    def test_every_entry_has_statement_and_boundary(self) -> None:
        payload = self.payload()
        for group in ("likes", "dislikes"):
            for entry in payload[group]:
                assert entry["statement"].strip(), entry["id"]
                assert entry["boundary"].strip(), entry["id"]

    def test_strength_in_range(self) -> None:
        payload = self.payload()
        for group in ("likes", "dislikes"):
            for entry in payload[group]:
                assert 0.0 < entry["strength"] <= 1.0, entry["id"]

    def test_learned_cap_is_bounded(self) -> None:
        """没有上限的后果不是"她懂得多"，而是"她什么都喜欢"。"""
        assert MAX_LEARNED_PREFERENCES <= 20
