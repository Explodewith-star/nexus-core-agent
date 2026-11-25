"""表情使用规则的纯函数测试：同一张的频率口径 + "对方是不是在点单"。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.domain.sticker_policy import (
    StickerAsk,
    StickerRule,
    StickerUse,
    admits,
    admits_globally,
    blocked_ids,
    is_sticker_request,
    least_recently_used,
    sticker_ask,
)

NOW = datetime(2026, 11, 12, 15, 0, tzinfo=UTC)
A = "a" * 32
B = "b" * 32


def rule(**kwargs: int) -> StickerRule:
    return StickerRule(
        same_per_hour=kwargs.get("per_hour", 2),
        same_min_gap=timedelta(minutes=kwargs.get("gap_minutes", 5)),
    )


class TestAdmits:
    def test_first_use_is_always_allowed(self) -> None:
        assert admits((), md5=A, now=NOW, rule=rule()) is True

    def test_blocked_inside_the_min_gap(self) -> None:
        uses = (StickerUse(md5=A, at=NOW),)
        assert admits(uses, md5=A, now=NOW + timedelta(minutes=4), rule=rule()) is False

    def test_allowed_after_the_min_gap(self) -> None:
        uses = (StickerUse(md5=A, at=NOW),)
        assert admits(uses, md5=A, now=NOW + timedelta(minutes=5), rule=rule()) is True

    def test_blocked_after_two_in_an_hour(self) -> None:
        """1 小时最多 2 次：第三次即使间隔够也要拦。"""
        uses = (
            StickerUse(md5=A, at=NOW),
            StickerUse(md5=A, at=NOW + timedelta(minutes=10)),
        )
        assert admits(uses, md5=A, now=NOW + timedelta(minutes=20), rule=rule()) is False

    def test_opens_again_once_the_earlier_use_leaves_the_hour(self) -> None:
        uses = (
            StickerUse(md5=A, at=NOW),
            StickerUse(md5=A, at=NOW + timedelta(minutes=10)),
        )
        assert admits(uses, md5=A, now=NOW + timedelta(minutes=61), rule=rule()) is True

    def test_other_stickers_are_independent(self) -> None:
        uses = (StickerUse(md5=A, at=NOW),)
        assert admits(uses, md5=B, now=NOW + timedelta(seconds=30), rule=rule()) is True

    def test_future_uses_do_not_count(self) -> None:
        """时钟回拨/乱序数据不该把当前这张判死。"""
        uses = (StickerUse(md5=A, at=NOW + timedelta(minutes=10)),)
        assert admits(uses, md5=A, now=NOW, rule=rule()) is True

    def test_empty_md5_is_rejected(self) -> None:
        assert admits((), md5="", now=NOW, rule=rule()) is False

    def test_rule_rejects_nonsense(self) -> None:
        with pytest.raises(ValueError):
            StickerRule(same_per_hour=0)


class TestAdmitsGlobally:
    """跨会话上限：单会话的「1 小时 2 次」看不出"她在四个群里各发了一遍"。"""

    def test_zero_means_unlimited(self) -> None:
        uses = tuple(StickerUse(md5=A, at=NOW) for _ in range(9))
        assert admits_globally(uses, md5=A, now=NOW, per_day=0) is True

    def test_blocked_after_the_daily_cap(self) -> None:
        uses = tuple(StickerUse(md5=A, at=NOW + timedelta(hours=i)) for i in range(4))
        assert admits_globally(uses, md5=A, now=NOW + timedelta(hours=5), per_day=4) is False

    def test_opens_again_after_24_hours(self) -> None:
        uses = tuple(StickerUse(md5=A, at=NOW) for _ in range(5))
        assert admits_globally(uses, md5=A, now=NOW + timedelta(hours=25), per_day=4) is True

    def test_only_the_same_sticker_counts(self) -> None:
        uses = tuple(StickerUse(md5=B, at=NOW) for _ in range(9))
        assert admits_globally(uses, md5=A, now=NOW, per_day=4) is True


class TestIsStickerRequest:
    @pytest.mark.parametrize(
        "text",
        [
            "发张别的表情包",
            "给洋哥发张别的表情包",
            "来一个表情",
            "换个表情",
            "再发一张吧",
            "发一张吧 求你了",
            "表情包发一个",
        ],
    )
    def test_requests_are_detected(self, text: str) -> None:
        assert is_sticker_request(text) is True

    @pytest.mark.parametrize(
        "text",
        [
            "这个表情包好好笑",
            "别发表情了",
            "不要发表情包",
            "你在干嘛呢",
            "",
            None,
        ],
    )
    def test_non_requests_are_rejected(self, text: str | None) -> None:
        assert is_sticker_request(text) is False


class TestStickerAsk:
    """三分类：抱怨重复不能落进"点单"那一支。

    2026-11-20 真实事故：用户说「换一张 这张你发的太多了」，旧实现判成点单，
    点单分支**放开**同张限制并告诉模型"哪张都行，包括你今天用过的"，
    于是 2 分钟后又发了一张一模一样的。
    """

    @pytest.mark.parametrize(
        "text",
        ["发张别的表情包", "来一个表情", "再发一张吧", "发一张吧 求你了", "表情包发一个"],
    )
    def test_order(self, text: str) -> None:
        assert sticker_ask(text) is StickerAsk.ORDER

    @pytest.mark.parametrize(
        "text",
        [
            "换一张 这张你发的太多了",
            "又发张重复的",
            "又是这张",
            "又是这个表情",
            "老是这张 换个表情",
            "这张表情包你发的太多了",
            "你发的表情包太多了",
        ],
    )
    def test_complaint(self, text: str) -> None:
        assert sticker_ask(text) is StickerAsk.COMPLAINT

    @pytest.mark.parametrize(
        "text",
        [
            "别发表情了",
            "不要发表情包",
            "你在干嘛呢",
            "这个表情包好好笑",
            "换个话题吧",
            "",
            None,
        ],
    )
    def test_none(self, text: str | None) -> None:
        assert sticker_ask(text) is StickerAsk.NONE

    @pytest.mark.parametrize(
        "text",
        ["你刚才说的重复了", "这个答案重复了", "你今天发的消息太多了"],
    )
    def test_complaining_about_text_is_not_a_sticker_request(self, text: str) -> None:
        """在说文字、不是在说表情：判成抱怨会把一句正常的话变成"必须发表情"。"""
        assert sticker_ask(text) is StickerAsk.NONE

    def test_complaint_wins_over_order(self) -> None:
        """抱怨里通常也含"发/换"：顺序反了就落进"允许用今天用过的"。"""
        assert sticker_ask("再发一张 别老是这张") is StickerAsk.COMPLAINT


class TestBlockedAndAlternatives:
    def test_blocked_covers_cooling_and_explicit_exclusions(self) -> None:
        uses = (StickerUse(md5=A, at=NOW),)
        blocked = blocked_ids(
            uses,
            catalog=(A, B),
            now=NOW + timedelta(minutes=1),
            rule=rule(),
            exclude={B},
        )
        assert blocked == {A, B}

    def test_least_recently_used_prefers_never_used(self) -> None:
        uses = (StickerUse(md5=A, at=NOW + timedelta(minutes=10)),)
        assert least_recently_used((A, "c" * 32), uses) == "c" * 32

    def test_least_recently_used_picks_the_older_one(self) -> None:
        uses = (
            StickerUse(md5=A, at=NOW),
            StickerUse(md5="c" * 32, at=NOW + timedelta(minutes=10)),
        )
        assert least_recently_used((A, "c" * 32), uses) == A

    def test_least_recently_used_respects_exclusions_then_gives_up(self) -> None:
        assert least_recently_used((A,), (), exclude={A}) == ""

    def test_ties_follow_catalog_order(self) -> None:
        assert least_recently_used(("c" * 32, A), ()) == "c" * 32
