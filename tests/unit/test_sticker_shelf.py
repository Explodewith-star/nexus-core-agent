"""表情架纯函数：标签校验、向量文本、收藏评分。"""

from __future__ import annotations

import pytest

from nexus.modules.conversation.domain.sticker_shelf import (
    FAVORITE_THRESHOLD,
    SCORE_WEIGHTS,
    looks_like_description,
    parse_label,
    reaction_from_like,
    same_scene_family,
    score_sticker,
)
from nexus.shared.domain.errors import InvalidValueError

GOOD = {
    "substitutes": ["你骂我也没用", "反正我摆烂", "我就这样了"],
    "emotion": ["理直气壮", "耍赖"],
    "action": ["摊手"],
    "subject": ["蓝毛", "表情脸"],
    "scene": "被指责但完全不打算认真回应时",
    "on_image_text": "你骂我也没用 因为我是吃白饭的蓝色大肥鱼",
    "vad": {"valence": 0.55, "arousal": -0.2, "dominance": 0.7},
}


class TestParseLabel:
    def test_accepts_the_full_shape(self) -> None:
        label = parse_label(GOOD)

        assert label.substitutes == ("你骂我也没用", "反正我摆烂", "我就这样了")
        assert label.scene.startswith("被指责")
        assert label.on_image_text.endswith("蓝色大肥鱼")
        assert label.valence == 0.55
        assert label.dominance == 0.7

    def test_rejects_missing_substitutes(self) -> None:
        with pytest.raises(InvalidValueError):
            parse_label({**GOOD, "substitutes": []})

    def test_rejects_too_few_substitutes(self) -> None:
        """一两句话的标签等于没有区分度：30 张目录里会撞。"""
        with pytest.raises(InvalidValueError):
            parse_label({**GOOD, "substitutes": ["你骂我也没用"]})

    def test_rejects_description_sentences(self) -> None:
        """写成"画面里有什么"的替代语会让检索全面跑偏。"""
        with pytest.raises(InvalidValueError):
            parse_label({**GOOD, "substitutes": ["一个蓝发女孩在摊手", "反正我摆烂", "我就这样了"]})

    def test_rejects_overlong_substitute(self) -> None:
        with pytest.raises(InvalidValueError):
            parse_label({**GOOD, "substitutes": ["这句话明显超过了十个字的限制", "摆烂", "就这样"]})

    def test_requires_scene(self) -> None:
        with pytest.raises(InvalidValueError):
            parse_label({**GOOD, "scene": ""})

    def test_truncates_overlong_scene_and_image_text(self) -> None:
        label = parse_label({**GOOD, "scene": "很" * 60, "on_image_text": "字" * 200})

        assert len(label.scene) <= 30
        assert len(label.on_image_text) <= 80

    def test_vad_clamps_and_tolerates_junk(self) -> None:
        label = parse_label({**GOOD, "vad": {"valence": 9, "arousal": "x", "dominance": -9}})

        assert label.valence == 1.0
        assert label.arousal is None
        assert label.dominance == -1.0

    def test_missing_vad_is_allowed(self) -> None:
        label = parse_label({k: v for k, v in GOOD.items() if k != "vad"})

        assert label.valence is None


class TestEmbeddingText:
    def test_puts_substitutes_first_then_scene_then_image_text(self) -> None:
        text = parse_label(GOOD).embedding_text

        assert text.startswith("你骂我也没用／反正我摆烂／我就这样了")
        assert "被指责" in text
        assert "图上的字" in text

    def test_prompt_line_carries_what_the_model_needs(self) -> None:
        line = parse_label(GOOD).prompt_line(md5="34bf3a4fb091e3df11d7346aef56cd61")

        assert line.startswith("34bf3a4f | ")
        assert "能替代：" in line
        assert "场景：" in line
        assert "34bf3a4fb091e3df11d7346aef56cd61" not in line


class TestLooksLikeDescription:
    @pytest.mark.parametrize(
        "sentence",
        ["一个蓝发女孩", "图中是蓝色的鱼", "穿着黑衣服", "正在摊手", "这张图很好看", "在盆里躺着"],
    )
    def test_flags_picture_descriptions(self, sentence: str) -> None:
        assert looks_like_description(sentence) is True

    @pytest.mark.parametrize(
        "sentence", ["你骂我也没用", "反正我摆烂", "我就这样了", "行行行我认输", "在吗"]
    )
    def test_passes_spoken_phrases(self, sentence: str) -> None:
        assert looks_like_description(sentence) is False


class TestScore:
    def test_all_zero_scores_zero(self) -> None:
        total, parts = score_sticker(reaction=0, taste=0, novelty=0, social=0)

        assert total == 0.0
        assert parts == {"reaction": 0.0, "taste": 0.0, "novelty": 0.0, "social": 0.0}

    def test_all_one_scores_one(self) -> None:
        total, _ = score_sticker(reaction=1, taste=1, novelty=1, social=1)

        assert total == 1.0
        assert sum(SCORE_WEIGHTS.values()) == pytest.approx(1.0)

    def test_reaction_dominates(self) -> None:
        """权重排序是刻意的：她自己的反应比"标签像不像她口味"更重要。"""
        liked, _ = score_sticker(reaction=1, taste=0, novelty=0, social=0)
        tasteful, _ = score_sticker(reaction=0, taste=1, novelty=0, social=0)

        assert liked > tasteful

    def test_threshold_is_reachable_but_not_trivial(self) -> None:
        strong, _ = score_sticker(reaction=0.7, taste=0.8, novelty=0.6, social=0.5)
        weak, _ = score_sticker(reaction=0.35, taste=0.4, novelty=0.2, social=0.3)

        assert strong >= FAVORITE_THRESHOLD
        assert weak < FAVORITE_THRESHOLD

    def test_clamps_out_of_range_inputs(self) -> None:
        total, parts = score_sticker(reaction=5, taste=-2, novelty=0.5, social=0.5)

        assert parts["reaction"] == 1.0
        assert parts["taste"] == 0.0
        assert 0.0 <= total <= 1.0


class TestReactionAndScene:
    @pytest.mark.parametrize(
        ("like", "expected"), [(0, 0.0), (1, 0.35), (2, 0.7), (3, 1.0), (9, 1.0), (-4, 0.0)]
    )
    def test_reaction_scale(self, like: int, expected: float) -> None:
        assert reaction_from_like(like) == expected

    def test_same_scene_family_groups_similar_prefixes(self) -> None:
        assert same_scene_family("被指责但不想认真回", "被指责但完全不打算回应") is True
        assert same_scene_family("被指责但不想认真回", "真的很委屈想哭") is False
        assert same_scene_family("", "被指责") is False


class TestStickerLabel:
    def test_round_trips_through_dict(self) -> None:
        label = parse_label(GOOD)
        again = parse_label(label.as_dict())

        assert again == label
