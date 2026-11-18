"""跨会话检索的触发规则（C1–C3）。

这些用例守的是一条**隐私边界**，不是功能开关：规则一旦放宽，A 群的话就会
被搬进 B 群。所以既要有"该触发"的正例，也要有"绝不能触发"的反例。
"""

from __future__ import annotations

import pytest

from nexus.modules.conversation.application.recall_scope import (
    RecallScope,
    allows_cross_conversation,
    scope_for,
)


@pytest.mark.parametrize(
    "text",
    ["最近有没有认识什么新朋友", "你在群里都认识谁啊", "上次说的那个人是谁来着", "见过这个人吗"],
)
def test_people_questions_need_the_world_scope(text: str) -> None:
    assert scope_for(text, direct=True) is RecallScope.AGENT_WORLD


@pytest.mark.parametrize(
    "text",
    [
        "上次你说过的那家火锅店",
        "之前聊的那个电影叫什么",
        "你还记得我说过要去西安吗",
        "那个群后来怎么了",
    ],
)
def test_recall_questions_need_the_same_person_scope(text: str) -> None:
    assert scope_for(text, direct=True) is RecallScope.SAME_PERSON


@pytest.mark.parametrize(
    "text",
    ["磁盘满了怎么处理", "今天好累", "嗯", "", None, "帮我写个正则"],
)
def test_ordinary_chat_stays_in_the_current_conversation(text: str | None) -> None:
    assert scope_for(text, direct=True) is RecallScope.CURRENT_ONLY


@pytest.mark.parametrize(
    "text",
    ["最近有没有认识什么新朋友", "上次你说过的那家火锅店", "你在群里认识谁"],
)
def test_group_chat_never_crosses_conversations(text: str) -> None:
    """R1：群里有第三方在场，一句都不能跨。"""
    assert scope_for(text, direct=False) is RecallScope.CURRENT_ONLY


@pytest.mark.parametrize("text", ["刚才群里说的那句是什么意思", "这条别发出去", "刚刚说的"])
def test_self_contained_questions_do_not_escalate(text: str) -> None:
    """问"刚刚/这条"的时候，答案就在这一轮里——升级范围只会捞回无关内容。"""
    assert scope_for(text, direct=True) is RecallScope.CURRENT_ONLY


def test_scope_helper_matches_enum() -> None:
    assert not allows_cross_conversation(RecallScope.CURRENT_ONLY)
    assert allows_cross_conversation(RecallScope.SAME_PERSON)
    assert allows_cross_conversation(RecallScope.AGENT_WORLD)
