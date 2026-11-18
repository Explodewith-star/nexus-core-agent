"""事务事实的词表与 scope 规则（F1）。

用户要的是「他英雄联盟王者、永劫无间会钩锁百裂」——这些事实脱离
"哪个游戏"就没意义，所以 scope 是必填项而不是可选项。
"""

from __future__ import annotations

import pytest

from nexus.modules.knowledge.domain.taxonomy import (
    SCOPED_PREDICATES,
    SET_PREDICATES,
    Predicate,
    ValueKind,
    parse_predicate,
    scope_required,
    value_kind,
)


@pytest.mark.parametrize(
    "predicate",
    [
        Predicate.GAME_IDENTITY,
        Predicate.GAME_RANK,
        Predicate.GAME_SKILL,
        Predicate.GAME_PREFERENCE,
    ],
)
def test_game_facts_require_a_scope(predicate: Predicate) -> None:
    """游戏类事实必须指定哪个游戏。

    "会钩锁百裂"不说是哪个游戏等于没说；"王者"不说哪个游戏会被安到别的游戏头上
    （真机上她说过「刘炼在你手里都得喊声哥」）。
    """
    assert scope_required(predicate) is True


def test_life_facts_do_not_require_a_scope() -> None:
    assert scope_required(Predicate.PET_ATTITUDE) is False
    assert scope_required(Predicate.FOOD_PREFERENCE) is False


def test_skills_and_attitudes_are_sets_not_blobs() -> None:
    """集合型事实各自成行。

    一个人在一个游戏里会很多招，对宠物也可能既喜欢猫又不喜欢狗；
    拼成一个字符串就是不可删除的 blob。
    """
    for predicate in (
        Predicate.GAME_SKILL,
        Predicate.PET_ATTITUDE,
        Predicate.FOOD_PREFERENCE,
        Predicate.LIFESTYLE_HABIT,
    ):
        assert value_kind(predicate) is ValueKind.SET


def test_rank_and_identity_are_scalar_per_scope() -> None:
    # 同一个游戏只能有一个段位、一个 ID；换游戏才是另一行（scope 不同）。
    assert value_kind(Predicate.GAME_RANK) is ValueKind.SCALAR
    assert value_kind(Predicate.GAME_IDENTITY) is ValueKind.SCALAR


def test_every_scoped_predicate_is_known_and_hinted() -> None:
    assert set(Predicate) >= SCOPED_PREDICATES
    assert set(Predicate) >= SET_PREDICATES


def test_legacy_food_predicate_normalizes_to_the_one_canonical_name() -> None:
    """``favorite_food`` 与 ``food_preference`` 曾经并存，同一件事就能存成两份。

    真机上同一件事存了四条（胡辣汤配油饼 / 小油条 / 油条泡胡辣汤 + ``favorite_food=油条``）。
    写入侧统一归一，才能让"改口"真的覆盖到同一键上。
    """
    assert parse_predicate("favorite_food") is Predicate.FOOD_PREFERENCE
    assert parse_predicate(" FOOD_PREFERENCE ") is Predicate.FOOD_PREFERENCE
    assert parse_predicate("胡说一个") is None
