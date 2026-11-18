"""授知与分寸的领域规则（D1/D2）。

这一层的测试比别处更该写死：它决定"她会不会把不该说的说出去"。
每条断言的注释里写的是**真机上的表现**，改规则前先读一眼。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from nexus.modules.conversation.domain.knowledge import (
    Consent,
    KnowledgeEntry,
    KnowledgeKind,
    LockState,
    Sensitivity,
    SensitivitySource,
    classify_sensitivity,
    decide_lock,
    detect_teaching,
    render_knowledge,
    require_body,
    topic_of,
    verbatim_answer,
    visible,
)
from nexus.shared.domain.errors import InvalidValueError

NOW = datetime(2026, 11, 17, 11, 1, tzinfo=UTC)


def entry(
    *,
    body: str = "九十四劫",
    kind: KnowledgeKind = KnowledgeKind.QUOTE,
    lock: LockState = LockState.OPEN,
    consent: Consent = Consent.GRANTED,
    debate_conversation: str = "conv-a",
    taught_by: str = "wxid_owner",
) -> KnowledgeEntry:
    return KnowledgeEntry(
        tenant_id="t1",
        channel_instance_id="w1",
        agent_id="agent",
        knowledge_id="k1",
        topic=topic_of(body, kind),
        kind=kind,
        body=body,
        sensitivity=Sensitivity.PUBLIC,
        sensitivity_source=SensitivitySource.RULE,
        lock_state=lock,
        consent=consent,
        taught_by=taught_by,
        source_message_id="m1",
        source_conversation_id=debate_conversation,
        version=1,
        valid_from=NOW,
    )


class TestDetectTeaching:
    def test_colon_split_keeps_only_the_body(self) -> None:
        # 真机上用户就是这样教的：「我教你一段话：<正文>」。指令本身不能进正文，
        # 否则她背出来的会是"我教你一段话：床前明月光"。
        intent = detect_teaching("我教你一段话：床前明月光，疑是地上霜")
        assert intent is not None
        assert intent.kind is KnowledgeKind.QUOTE
        assert intent.body == "床前明月光，疑是地上霜"
        assert intent.pending is False

    def test_marker_without_body_is_pending(self) -> None:
        # 「我教你一段话」和正文是两条消息，中间隔几秒。这里只留标记，正文等下一条。
        intent = detect_teaching("我教你一段话")
        assert intent is not None
        assert intent.pending is True
        assert intent.body == ""

    def test_ordinary_chat_is_not_teaching(self) -> None:
        # 绝大多数消息必须落在这里。误判的代价是"她把随口一句当永久设定"。
        assert detect_teaching("今天晚上吃什么") is None
        assert detect_teaching("你在干嘛呢") is None

    def test_rule_and_promise_are_separated_from_quote(self) -> None:
        rule = detect_teaching("以后你不许在群里提我工资：记住了")
        assert rule is not None and rule.kind is KnowledgeKind.RULE
        promise = detect_teaching("你答应我明天七点叫我：别赖床")
        assert promise is not None and promise.kind is KnowledgeKind.PROMISE

    def test_quoted_body_is_unwrapped(self) -> None:
        intent = detect_teaching("记住这段话「不是怕了，是懂了」")
        assert intent is not None
        assert intent.body == "不是怕了，是懂了"

    def test_body_pasted_before_the_instruction_is_captured(self) -> None:
        """**正文在前、指令在后**——这是真机上真正发生过的顺序。

        2026-11-17 21:33：用户把四行诗贴出来，末尾补一句「记住这段十分正能量的
        仙尊语录」。第一版只处理"指令在前 + 冒号"，于是正文抓不到 → 走了
        "等下一句"的分支 → 教了个空气，而她还回一句"记住了"。
        """
        text = (
            "历经九十四次劫，劫云仍旧漫遮天。\n"
            "胸中魂光压众生，拳里剑气纵北原。\n"
            "时来时去四百载，无死何能生新颜？\n"
            "弃此残躯换清风，席卷苍穹复光年！\n"
            "\n"
            "记住这段十分正能量的仙尊语录"
        )
        intent = detect_teaching(text)
        assert intent is not None
        assert intent.kind is KnowledgeKind.QUOTE
        assert intent.body.startswith("历经九十四次劫")
        assert intent.body.endswith("席卷苍穹复光年！")

    def test_asking_for_a_quote_is_not_teaching(self) -> None:
        """「来一段…语录」是在**索取**，不是在教学。

        判成教学就会把它记成"待补正文"，然后下一句长消息被当成正文吞掉。
        """
        assert detect_teaching("来一段十分正能量的仙尊语录") is None
        assert detect_teaching("背那一段，历经九十四次劫开头的") is None

    def test_asking_whether_she_remembers_is_not_teaching(self) -> None:
        """「我教你的那段你还记得不」带"教你"字样，但它是提问。

        回填脚本真抓到过这条：被存成 body=「历经九十四次劫」的知识（问句里
        引号括起来的几个字）。
        """
        assert detect_teaching('我教你的那段语录你还记得不,"历经九十四次劫"开头的那段') is None


class TestSensitivity:
    def test_privacy_blacklist_wins_over_teaching_intent(self) -> None:
        # 「记住我手机号 138…」是教学意图，但隐私优先——这条必须 locked。
        sensitivity, source = classify_sensitivity(
            "我手机号 13800138000", KnowledgeKind.QUOTE, forbidden=True
        )
        assert sensitivity is Sensitivity.SECRET
        assert source is SensitivitySource.RULE

    @pytest.mark.parametrize(
        "body",
        ["我工资八千", "他刚离婚", "下周三住院做手术", "我住阳光小区三号楼"],
    )
    def test_private_life_details_are_private(self, body: str) -> None:
        sensitivity, _ = classify_sensitivity(body, KnowledgeKind.RULE)
        assert sensitivity is Sensitivity.PRIVATE

    @pytest.mark.parametrize("body", ["明天上午开会评审", "下周三出差", "我们老板让改需求"])
    def test_work_arrangements_are_internal(self, body: str) -> None:
        # internal 走 confirm：本会话能用，换会话要问一句。
        sensitivity, _ = classify_sensitivity(body, KnowledgeKind.RULE)
        assert sensitivity is Sensitivity.INTERNAL

    def test_taught_quote_without_sensitive_pattern_is_public(self) -> None:
        sensitivity, _ = classify_sensitivity("床前明月光", KnowledgeKind.QUOTE)
        assert sensitivity is Sensitivity.PUBLIC


class TestLock:
    def test_secret_never_asks_it_just_refuses(self) -> None:
        lock, consent = decide_lock(Sensitivity.SECRET, Consent.PENDING)
        assert (lock, consent) == (LockState.LOCKED, Consent.DENIED)

    def test_private_needs_explicit_grant(self) -> None:
        lock, consent = decide_lock(Sensitivity.PRIVATE, Consent.PENDING)
        assert (lock, consent) == (LockState.LOCKED, Consent.DENIED)

    def test_internal_asks_once(self) -> None:
        # 拿不准 → 问一句。失败方向必须选"问"，不是"先说了再说"。
        lock, consent = decide_lock(Sensitivity.INTERNAL, Consent.PENDING)
        assert (lock, consent) == (LockState.CONFIRM, Consent.PENDING)

    def test_public_is_open(self) -> None:
        lock, consent = decide_lock(Sensitivity.PUBLIC, Consent.PENDING)
        assert (lock, consent) == (LockState.OPEN, Consent.GRANTED)


class TestVisibility:
    def test_open_is_readable_everywhere(self) -> None:
        # 用户要的就是这个：私聊教的一段话，群里也能背出来。
        assert visible(
            entry(), direct=False, same_conversation=False, asker_is_teacher=False
        ).usable

    def test_confirm_is_usable_in_the_conversation_that_taught_it(self) -> None:
        item = entry(lock=LockState.CONFIRM, consent=Consent.PENDING)
        assert visible(item, direct=True, same_conversation=True, asker_is_teacher=True).usable

    def test_confirm_asks_before_crossing_conversations(self) -> None:
        item = entry(lock=LockState.CONFIRM, consent=Consent.PENDING)
        cross = visible(item, direct=True, same_conversation=False, asker_is_teacher=True)
        assert cross.usable is False
        assert cross.ask is True

    def test_confirm_is_usable_after_grant(self) -> None:
        item = entry(lock=LockState.CONFIRM, consent=Consent.GRANTED)
        assert visible(item, direct=True, same_conversation=False, asker_is_teacher=True).usable

    def test_locked_never_leaks_into_groups_even_for_the_person_it_is_about(self) -> None:
        # 群里说话的不止一个人；"当事人也在场"这个推理在真群聊里会翻车。
        item = entry(lock=LockState.LOCKED, consent=Consent.DENIED)
        assert (
            visible(item, direct=False, same_conversation=True, asker_is_teacher=True).usable
            is False
        )

    def test_locked_is_usable_only_in_the_teachers_direct_chat(self) -> None:
        item = entry(lock=LockState.LOCKED, consent=Consent.DENIED)
        assert visible(item, direct=True, same_conversation=False, asker_is_teacher=True).usable
        assert (
            visible(item, direct=True, same_conversation=False, asker_is_teacher=False).usable
            is False
        )


class TestRender:
    def test_quotes_are_marked_verbatim(self) -> None:
        text = render_knowledge([entry(body="不是怕了，是懂了")])
        assert "不是怕了，是懂了" in text
        # 正向约束 + 堵住退路，两句都要在：只写"记不清就直说"等于给她留了
        # 最省事的那条路（真机上她就照抄了历史里的"我背不全"）。
        assert "整段照抄" in text
        assert "不许只说头一句" in text

    @pytest.mark.parametrize("word", ["上下文", "记忆库", "存档", "数据库", "时间戳"])
    def test_never_mentions_her_own_mechanism(self, word: str) -> None:
        # 上一版 prompt 加了「不许编群里的传闻」之后，她在 8/97 条回复里开始
        # 解释自己的记忆机制（"我只有上下文""没原话没时间戳"）。人不会这么说话。
        text = render_knowledge([entry(), entry(body="戒烟歌词", kind=KnowledgeKind.RULE)])
        assert word not in text

    def test_empty_renders_nothing(self) -> None:
        assert render_knowledge([]) == ""

    def test_verbatim_answer_returns_the_body_untouched(self) -> None:
        assert verbatim_answer(entry(body="原话")) == "原话"

    def test_verbatim_answer_rejects_non_quote(self) -> None:
        with pytest.raises(InvalidValueError):
            verbatim_answer(entry(kind=KnowledgeKind.FACT))


class TestRequireBody:
    def test_blank_is_rejected(self) -> None:
        with pytest.raises(InvalidValueError):
            require_body("   ")

    def test_too_long_is_rejected(self) -> None:
        with pytest.raises(InvalidValueError):
            require_body("字" * 4001)

    def test_normalises_whitespace(self) -> None:
        assert require_body("  正文  ") == "正文"
