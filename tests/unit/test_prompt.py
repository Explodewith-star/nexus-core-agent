from __future__ import annotations

import pytest

from nexus.modules.conversation.application.prompt import (
    DynamicBlocks,
    StableBlocks,
    assemble_prompt,
    find_volatile_markers,
)
from nexus.shared.application.llm import LlmRole
from nexus.shared.domain.errors import InvalidValueError

STABLE = StableBlocks(
    rules="你是群聊助手，回复不超过两句。",
    persona="人格：大肥鱼，语速慢，偶尔用咩。",
    tool_contract="可用工具：none",
)


def test_system_message_holds_only_stable_blocks() -> None:
    prompt = assemble_prompt(
        STABLE,
        DynamicBlocks(memory="用户喜欢喝茶", recent_messages="小明：在吗", instruction="回一句"),
    )

    system = prompt.messages[0]
    assert system.role is LlmRole.SYSTEM
    assert "大肥鱼" in system.content
    assert "喝茶" not in system.content
    assert "小明" not in system.content


def test_dynamic_content_goes_to_user_message() -> None:
    prompt = assemble_prompt(
        STABLE, DynamicBlocks(memory="用户喜欢喝茶", recent_messages="小明：在吗")
    )

    user = prompt.messages[1]
    assert user.role is LlmRole.USER
    assert "喝茶" in user.content
    assert "小明：在吗" in user.content


def test_recalled_block_sits_between_recent_and_instruction() -> None:
    """「更早的相关对话」必须排在「最近对话」之前、「本轮要求」之后。

    顺序错了的后果不是报错，是模型把三天前的事当成刚发生的——它只会
    照着 Prompt 的顺序理解时间。
    """
    prompt = assemble_prompt(
        STABLE,
        DynamicBlocks(
            recent_messages="对方: 那要是清完还满呢",
            recalled_messages="10-28 20:00 对方: 我上周在学摄影",
            instruction="回一句",
        ),
    )

    content = prompt.messages[1].content
    assert content.index("更早的相关对话") < content.index("最近对话")
    assert content.index("最近对话") < content.index("本轮要求")


def test_recalled_block_is_absent_when_empty() -> None:
    """没有召回结果时不能留下空标题——那会让模型以为"有内容但它看不到"。"""
    prompt = assemble_prompt(
        STABLE, DynamicBlocks(recent_messages="对方: 在吗", instruction="回一句")
    )

    assert "更早的相关对话" not in prompt.messages[1].content


def test_fingerprint_is_stable_across_dynamic_changes() -> None:
    first = assemble_prompt(STABLE, DynamicBlocks(memory="A"))
    second = assemble_prompt(STABLE, DynamicBlocks(memory="B", recent_messages="C"))

    assert first.system_fingerprint == second.system_fingerprint
    assert first.messages[0].content == second.messages[0].content
    assert first.messages[1].content != second.messages[1].content


def test_fingerprint_changes_when_stable_changes() -> None:
    other = StableBlocks(rules=STABLE.rules, persona="完全不同的人格")

    assert (
        assemble_prompt(STABLE, DynamicBlocks()).system_fingerprint
        != assemble_prompt(other, DynamicBlocks()).system_fingerprint
    )


def test_empty_dynamic_blocks_still_produce_user_message() -> None:
    prompt = assemble_prompt(STABLE, DynamicBlocks())

    assert prompt.messages[1].content == "（无新消息）"


def test_volatile_timestamp_in_stable_is_rejected() -> None:
    leaking = StableBlocks(
        rules="当前时间 2026-10-30T12:00:00+08:00，请注意。",
        persona="大肥鱼",
    )

    with pytest.raises(InvalidValueError):
        assemble_prompt(leaking, DynamicBlocks())


def test_volatile_uuid_in_stable_is_rejected() -> None:
    leaking = StableBlocks(
        rules="会话 ID 550e8400-e29b-41d4-a716-446655440000",
        persona="大肥鱼",
    )

    with pytest.raises(InvalidValueError):
        assemble_prompt(leaking, DynamicBlocks())


def test_missing_rules_or_persona_is_rejected() -> None:
    with pytest.raises(InvalidValueError):
        assemble_prompt(StableBlocks(rules="", persona="x"), DynamicBlocks())
    with pytest.raises(InvalidValueError):
        assemble_prompt(StableBlocks(rules="x", persona="  "), DynamicBlocks())


def test_find_volatile_markers_detects_both_kinds() -> None:
    markers = find_volatile_markers("时间 2026-10-30 12:00 与 550e8400-e29b-41d4-a716-446655440000")

    assert len(markers) == 2
