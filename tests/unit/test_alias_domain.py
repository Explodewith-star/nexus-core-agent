"""称呼归一化与介绍动作识别（G4）。

真机（2026-11-18 09:22）：群里说「这位就是松洋师傅，除此之外你可以叫他孪蛋」，
当轮认得；10:02 换个会话问「李孪蛋是谁」→「没听过这号人」。
下面每条都钉“从哪句话里认得出哪些称呼”，且**宁可漏认不可错认**。
"""

from __future__ import annotations

import pytest

from nexus.modules.conversation.domain.alias import (
    equivalent_pairs,
    introduced_aliases,
    is_alias,
    normalize_alias,
)


class TestNormalize:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (" 孪蛋 ", "孪蛋"),
            ("@松洋师傅", "松洋师傅"),
            ("「洋哥」", "洋哥"),
            ("李孪蛋\u2005", "李孪蛋"),
            ("", ""),
        ],
    )
    def test_strips_noise(self, raw: str, expected: str) -> None:
        assert normalize_alias(raw) == expected

    def test_pronouns_are_not_aliases(self) -> None:
        # 代词不能变成称呼，否则会把"他"当成一个人存起来。
        for word in ("他", "你", "我", "这位", "谁"):
            assert not is_alias(word)


class TestIntroduced:
    def test_point_at_and_call_him(self) -> None:
        text = "你记住了 @李孪蛋 这位就是松洋师傅 除此之外你可以叫他孪蛋"
        aliases = introduced_aliases(text)
        assert "松洋师傅" in aliases
        assert "孪蛋" in aliases

    def test_plain_chat_introduces_nothing(self) -> None:
        for text in (
            "今天好热啊",
            "你是不是傻",
            "这个游戏好玩吗",
        ):
            assert introduced_aliases(text) == ()

    def test_third_party_relationship_is_not_an_introduction(self) -> None:
        # 「X 是我朋友」是关系推断，不是介绍动作。群里推关系必然张冠李带。
        assert introduced_aliases("张三是我朋友，他很好说话") == ()


class TestEquivalent:
    def test_x_is_y(self) -> None:
        assert equivalent_pairs("洋哥就是孪蛋") == (("洋哥", "孪蛋"),)

    def test_also_called(self) -> None:
        pairs = equivalent_pairs("松洋师傅也叫洋哥")
        assert pairs == (("松洋师傅", "洋哥"),)

    def test_identical_sides_are_ignored(self) -> None:
        assert equivalent_pairs("孪蛋就是孪蛋") == ()
