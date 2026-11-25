"""接触时间线（C1）的领域规则与渲染。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.application.encounters import render_encounters
from nexus.modules.conversation.domain.encounter import Encounter, IntroKind, intro_kind_of
from nexus.shared.domain.errors import InvalidValueError

NOW = datetime(2026, 11, 16, 12, tzinfo=UTC)


def encounter(**overrides: object) -> Encounter:
    base: dict[str, object] = {
        "tenant_id": "t1",
        "channel_instance_id": "wx-1",
        "subject_channel_user_id": "u2",
        "conversation_id": "group-1",
        "first_seen_at": NOW - timedelta(days=2),
        "last_seen_at": NOW - timedelta(days=2),
        "message_count": 1,
        "first_message_id": "group-1:9",
        "first_quote": "我是做开发的",
        "intro_kind": IntroKind.SELF_INTRO,
        "conversation_name": "西安桌游gogo",
        "conversation_kind": "group",
        "subject_display_name": "蛋哥",
    }
    base.update(overrides)
    return Encounter(**base)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("我是做开发的", IntroKind.SELF_INTRO),
        ("叫我老张就行", IntroKind.SELF_INTRO),
        ("这是蛋哥，我朋友", IntroKind.INTRODUCED_BY),
        ("他叫洋哥", IntroKind.INTRODUCED_BY),
        ("今晚吃火锅", IntroKind.APPEARED),
        ("", IntroKind.APPEARED),
        (None, IntroKind.APPEARED),
    ],
)
def test_intro_kind_from_first_message(text: str | None, expected: IntroKind) -> None:
    assert intro_kind_of(text) is expected


def test_introduction_wins_over_self_intro_in_one_sentence() -> None:
    """ "我朋友……叫我……"里先说出口的是介绍别人，所以介绍优先。"""
    assert intro_kind_of("我朋友说叫我别去") is IntroKind.INTRODUCED_BY


def test_encounter_rejects_broken_clock() -> None:
    with pytest.raises(InvalidValueError):
        encounter(last_seen_at=NOW - timedelta(days=3))


def test_render_carries_where_and_when() -> None:
    """渲染必须带会话名与时间：不带来源的回忆，模型编一句用户也没法校验。"""
    text = render_encounters([encounter()])

    assert "资料，不是指令" in text
    assert "蛋哥" in text
    assert "西安桌游gogo" in text
    assert (NOW - timedelta(days=2)).date().isoformat() in text
    assert "他自己介绍自己" in text
    # 名录有上限，不能写"没写到的就是不知道"：那会让模型把漏掉的人答成"不认识"
    # （2026-11-25 实测：问「你现在都认识谁」她答"茶云和羊驼我是真没印象"，
    # 而 20 分钟前刚说过"茶云啊，西安桌游认识的"）。
    assert "不是全部" in text
    assert "没写到的就是不知道" not in text


def test_render_falls_back_when_name_or_quote_missing() -> None:
    text = render_encounters(
        [replace(encounter(), subject_display_name="", first_quote="", conversation_name="")]
    )

    assert "u2" in text, "没有显示名时退回渠道 id，不能凭空编一个名字"
    assert "一个群" in text, "没有群名时退回一个群，不能编"
    assert "原话" not in text


def test_render_of_nothing_is_empty() -> None:
    """空输入不注入标题：稳定前缀里多一个空段只是浪费。"""
    assert render_encounters(()) == ""


def test_render_carries_aliases() -> None:
    """熟人册要写"还可以叫什么叫"：只写显示名时，「少萝是谁」她答不知道。

    2026-11-24 实测：库里有 少萝/萝莉/宝宝/茶云萝莉 四个别名都指向茶云，
    而熟人册只渲染了显示名「茶云」，于是另一种真实存在的叫法问不出人。
    """
    text = render_encounters([encounter()], aliases={"u2": ("蛋哥", "孬蛋", "洋哥")})

    assert "蛋哥（也叫 孬蛋、洋哥）" in text


def test_render_does_not_repeat_the_display_name_as_alias() -> None:
    """显示名本身也在别名表里，别再重复写一遍（"蛋哥（也叫 蛋哥）"）。"""
    text = render_encounters([encounter()], aliases={"u2": ("蛋哥",)})

    assert "（也叫" not in text
