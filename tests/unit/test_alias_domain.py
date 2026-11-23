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
    self_aliases,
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


class TestRealIntroductions:
    """2026-11-23 复盘的三条真实介绍，旧规则一条都没认出来。"""

    def test_this_is_name(self) -> None:
        # 「给你介绍一下 这是萝莉 你可以叫他少萝 ...」——旧版 `_POINT_AT` 没有「这是」。
        aliases = introduced_aliases("给你介绍一下 这是萝莉 你可以叫他少萝")
        assert "萝莉" in aliases
        assert "少萝" in aliases

    def test_called_as(self) -> None:
        aliases = introduced_aliases("补录姐是 Blue 你也可以称之为Blue姐")
        assert "Blue姐" in aliases

    def test_self_intro_mid_sentence(self) -> None:
        """「我是松洋，你也可以叫我孬蛋，肥鱼师傅」——名字夹在长句中间。

        没有旁证时**一条都不收**：中文里它和「我是急性子」同形，
        而绑错的代价是她拿一个句子碎片去称呼人。
        """
        text = "我是松洋，你也可以叫我孬蛋，肥鱼师傅"
        assert self_aliases(text) == ()
        assert self_aliases(text, known_names=("松洋",)) == ("松洋",)
        assert self_aliases(text, known_names=("李孬蛋",)) == ("孬蛋",)

    def test_self_intro_without_punctuation(self) -> None:
        # 没有标点时不能把整句吞成一个"名字"。
        assert self_aliases("我是松洋你也可以叫我孬蛋", known_names=("李孬蛋",)) == ("孬蛋",)

    def test_predicate_is_not_a_name(self) -> None:
        for text in ("我是说真的", "我觉得还行", "我是来玩的"):
            assert self_aliases(text) == ()

    def test_possessive_claim_is_not_a_name(self) -> None:
        """真机历史里真抽出来过：『我是你的主人』『我是急性子』。

        它们和「我是松洋」形状完全一样，只能靠旁证区分；没有旁证时宁可不记——
        绑错了她会拿「你的主人」去称呼人。
        """
        assert self_aliases("我是你的主人") == ()
        assert self_aliases("我是急性子") == ()
        assert self_aliases("我是你的创造者", known_names=("+",)) == ()

    def test_someone_telling_me_to_do_something_is_not_my_name(self) -> None:
        """「(他)叫我去X」和「叫我X」同形，这是历史回填踩到的真实误抽。"""
        for text in (
            "兄弟天天叫我打联盟",
            "不是你叫我通宵打LOL上分的",
            "我发小天天叫我去网吧cf",
            "叫我去呢",
            "当初叫我我还寻思这游戏能有多好玩",
        ):
            assert self_aliases(text) == (), text

    def test_standalone_naming_still_works(self) -> None:
        # 整句就是「叫我X」时不需要旁证：这是明确的命名动作。
        assert self_aliases("叫我8号") == ("8号",)
        assert self_aliases("以后大家叫我老鹅") == ("老鹅",)
        assert self_aliases("就叫我小明就行") == ("小明",)

    def test_question_is_not_a_name(self) -> None:
        for text in ("这是怎么回事", "这是啥意思啊", "这是谁"):
            assert introduced_aliases(text) == ()

    def test_sound_alike_explanation_is_not_a_name(self) -> None:
        # 「补录就是Blue的谐音」右侧是解释不是称呼；旧版会把它抽成一条别名。
        assert equivalent_pairs("补录就是Blue的谐音") == ()
