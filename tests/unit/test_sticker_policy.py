"""表情使用规则的纯函数测试：同一张的频率口径 + "对方是不是在点单"。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.domain.sticker_policy import (
    StickerRule,
    StickerUse,
    admits,
    is_sticker_request,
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
