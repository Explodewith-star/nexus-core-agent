from __future__ import annotations

import pytest

from nexus.modules.conversation.application.prompt import (
    DIRECT_RULES,
    GROUP_RULES,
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


def test_group_rules_answer_question_before_nickname_banter() -> None:
    assert "必须先回答具体问题，再简短接住打趣" in GROUP_RULES
    assert "不要只纠正称呼而漏掉问题" in GROUP_RULES


def test_commitment_rules_require_a_confirmed_current_conversation_record() -> None:
    for rules in (GROUP_RULES, DIRECT_RULES):
        assert "用户确认过的当前会话记录" in rules
        assert "只有对方按“记一下：谁欠谁：事项”提出并回复确认后" in rules
        assert "完成状态只按“结清：谁欠谁：事项”" in rules


def test_direct_chat_rules_prefer_short_natural_replies() -> None:
    assert "日常聊天默认一条短消息、一两句话，目标不超过 60 字" in DIRECT_RULES
    assert "连环追问" in DIRECT_RULES


def test_human_texture_rules_are_present_in_both_scopes() -> None:
    """人味纹理规则两条链路都要有。

    2026-11-10 复盘 49 条真机回复：100% 是「描述 → 评价 → 反问」三段式、
    长度几乎相等，「挺+X」出现 9 次，没有一次负面评价。用户的原话是
    「别说我认我认的，像人机一样」——这条规则治的就是那个。
    """
    for rules in (GROUP_RULES, DIRECT_RULES):
        # 长度分布必须写成次数约束；写成「可以短一点」等于没写。
        assert "十次里至少四次只回半句或一个词" in rules
        # 不许每条都以评价/反问收尾。
        assert "不要每条都以评价或反问收尾" in rules
        # 允许负面评价。
        assert "一般就说「一般」" in rules
        # 工程腔黑名单。
        assert "不许说「我这边」" in rules
        # 不许自证。
        assert "不许解释、不许自证" in rules


def test_rules_treat_a_transcript_as_heard_speech() -> None:
    """回归 2026-11-09 真机：转写成功了她却回「我真听不到，你打字吧」。

    语音进来时已经是文字，模型按"我是语言模型"推断自己没耳朵——必须显式写成
    约束：拿到文字就等于听见了，不能说听不到/让对方打字。
    """
    for rules in (GROUP_RULES, DIRECT_RULES):
        assert "那就等于你听见了" in rules
        assert "我听不到声音" in rules
        assert "你打字说" in rules
        # 真的什么都没拿到时仍要允许她说明——不能一刀切成"永远说看得见"。
        assert "才可以说看不到/听不到" in rules


def test_chat_rules_avoid_routine_terminal_periods_but_keep_tone_marks() -> None:
    for rules in (GROUP_RULES, DIRECT_RULES):
        assert "短句和普通陈述句不要以句号" in rules
        assert "只有语气确实需要时" in rules
        assert "不要改动句中标点和句意" in rules


def test_persona_rules_do_not_turn_body_state_or_sulk_into_a_catchphrase() -> None:
    for rules in (GROUP_RULES, DIRECT_RULES):
        assert "会饿" not in rules
        assert "身体感受和情绪反应只在" in rules
        assert "不要夸大情绪" in rules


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


def test_partner_role_is_dynamic_not_part_of_the_stable_prefix() -> None:
    partner = "对方是你的创造者。"

    prompt = assemble_prompt(STABLE, DynamicBlocks(partner=partner))

    assert prompt.messages[0].content == STABLE.render()
    assert "## 你在跟谁说话" in prompt.messages[1].content
    assert partner in prompt.messages[1].content
