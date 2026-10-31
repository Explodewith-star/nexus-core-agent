"""「话头悬着」检测的测试（P5）。

这一层的每一条规则都对应一个真机上会被骂的行为：
刚说完就自己接（像机器）、三天后才答（对方早忘了）、群聊里主动抛话题
（最强的机器指纹）、把"下次聊"当成邀请（变成催命）。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.domain.hanging import (
    MAX_SILENCE,
    MIN_SILENCE,
    SELF_LOOP_DELAY,
    HungKind,
    HungThread,
    classify,
    detect,
    follow_up_cost_ok,
    follow_up_instruction,
)

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


def at(**kwargs: float) -> datetime:
    return NOW - timedelta(**kwargs)


# ------------------------------------------------------------------ 分类


class TestClassify:
    @pytest.mark.parametrize(
        "text",
        [
            "晚上吃什么好呢",
            "你在干嘛呀",
            "明天降温了吧",
            "几点集合",
        ],
    )
    def test_questions(self, text: str) -> None:
        assert classify(text, from_agent=False) is HungKind.QUESTION_UNANSWERED

    @pytest.mark.parametrize("text", ["有人知道吗", "谁懂啊", "求推荐一个耳机", "在线等"])
    def test_help_requests_outrank_plain_questions(self, text: str) -> None:
        """求助型更硬：所有人都在等别人答，它最容易一直悬着。"""
        assert classify(text, from_agent=False) is HungKind.HELP_UNANSWERED

    @pytest.mark.parametrize("text", ["累死了", "我今天崩溃", "加班到十点"])
    def test_emotion(self, text: str) -> None:
        assert classify(text, from_agent=False) is HungKind.EMOTION_UNMET

    @pytest.mark.parametrize("text", ["有人一起吗", "要不要一起去", "开黑组队"])
    def test_invitation(self, text: str) -> None:
        assert classify(text, from_agent=False) is HungKind.INVITATION_UNMET

    @pytest.mark.parametrize("text", ["今天天气不错", "刚吃完饭", ""])
    def test_plain_statement_is_not_a_thread(self, text: str) -> None:
        assert classify(text, from_agent=False) is None

    def test_agent_own_closing_is_an_open_loop(self) -> None:
        assert classify("我先去忙了，下次聊", from_agent=True) is HungKind.SELF_OPEN_LOOP

    def test_agent_own_ordinary_message_is_not(self) -> None:
        """她说过的话**绝大多数**不是欠账，否则她每天都会"想起"自己。"""
        assert classify("那就吃火锅吧", from_agent=True) is None

    def test_other_persons_closing_is_not_an_open_loop(self) -> None:
        """对方说「下次聊」是他不想聊了，不是邀约。"""
        assert classify("我先去忙了，下次聊", from_agent=False) is None


# ------------------------------------------------------------------ 时机


class TestDetect:
    def test_just_spoken_is_too_soon(self) -> None:
        """刚安静 1 分钟就自己接一句，是最像机器的行为。"""
        assert (
            detect(
                "你在干嘛呀",
                from_agent=False,
                since=at(seconds=60),
                now=NOW,
                allow_open_loop=True,
            )
            is None
        )

    def test_after_ten_minutes_it_is_a_thread(self) -> None:
        thread = detect(
            "你在干嘛呀",
            from_agent=False,
            since=at(minutes=30),
            now=NOW,
            allow_open_loop=True,
        )
        assert thread is not None
        assert thread.kind is HungKind.QUESTION_UNANSWERED
        assert thread.elapsed == timedelta(minutes=30)

    def test_three_days_later_is_too_late(self) -> None:
        """三天前的问句现在才答，对方早就忘了自己问过什么。"""
        assert (
            detect(
                "你在干嘛呀",
                from_agent=False,
                since=NOW - MAX_SILENCE - timedelta(minutes=1),
                now=NOW,
                allow_open_loop=True,
            )
            is None
        )

    def test_open_loop_needs_longer_than_a_question(self) -> None:
        """「下次聊」两天内提太急，对方会觉得被催。"""
        assert (
            detect(
                "下次聊",
                from_agent=True,
                since=NOW - SELF_LOOP_DELAY + timedelta(hours=1),
                now=NOW,
                allow_open_loop=True,
            )
            is None
        )
        thread = detect(
            "下次聊",
            from_agent=True,
            since=NOW - SELF_LOOP_DELAY - timedelta(hours=1),
            now=NOW,
            allow_open_loop=True,
        )
        assert thread is not None

    def test_open_loop_is_refused_when_disallowed(self) -> None:
        """``allow_open_loop=False``（群聊）时她的话一律不算话头。

        群聊里她说过「回头聊」然后一周没吭声是完全正常的，
        把它当成欠账会变成骚扰。
        """
        assert (
            detect(
                "下次聊",
                from_agent=True,
                since=NOW - SELF_LOOP_DELAY - timedelta(days=1),
                now=NOW,
                allow_open_loop=False,
            )
            is None
        )

    def test_open_loop_has_no_upper_limit(self) -> None:
        """两周前她说"回头聊"再冒出来，仍然合理——人真的会这样。"""
        thread = detect(
            "下次聊",
            from_agent=True,
            since=NOW - timedelta(days=14),
            now=NOW,
            allow_open_loop=True,
        )
        assert thread is not None

    def test_min_silence_is_ten_minutes(self) -> None:
        assert timedelta(minutes=10) == MIN_SILENCE


# ------------------------------------------------------------------ 指令


class TestInstruction:
    def test_instruction_quotes_the_actual_line(self) -> None:
        """只说"可以主动找话题"会让模型开始播报天气——必须接具体那根线。"""
        thread = detect(
            "这个怎么弄呀",
            from_agent=False,
            since=at(minutes=30),
            now=NOW,
            allow_open_loop=True,
        )
        assert thread is not None
        text = follow_up_instruction(thread, is_direct=True)
        assert "这个怎么弄呀" in text
        assert "一两句话" in text

    def test_question_instruction_forbids_guessing(self) -> None:
        thread = detect(
            "这是什么原理呀",
            from_agent=False,
            since=at(minutes=30),
            now=NOW,
            allow_open_loop=True,
        )
        assert thread is not None
        assert "不要猜" in follow_up_instruction(thread, is_direct=True)

    def test_open_loop_instruction_forbids_recap_voice(self) -> None:
        """「上次我们聊过…」是客服腔，不是人。"""
        thread = detect(
            "下次聊",
            from_agent=True,
            since=NOW - timedelta(days=3),
            now=NOW,
            allow_open_loop=True,
        )
        assert thread is not None
        assert "复述腔" in follow_up_instruction(thread, is_direct=True)


# ------------------------------------------------------------------ 额度


class TestCostGate:
    def _thread(self, text: str, *, minutes: int = 30) -> HungThread:
        thread = detect(
            text,
            from_agent=False,
            since=at(minutes=minutes),
            now=NOW,
            allow_open_loop=True,
        )
        assert thread is not None
        return thread

    def test_already_spoken_today_blocks(self) -> None:
        assert not follow_up_cost_ok(self._thread("你在干嘛呀"), spoken_today=True, min_gap_ok=True)

    def test_min_gap_blocks(self) -> None:
        assert not follow_up_cost_ok(
            self._thread("你在干嘛呀"), spoken_today=False, min_gap_ok=False
        )

    def test_plain_question_passes(self) -> None:
        assert follow_up_cost_ok(self._thread("你在干嘛呀"), spoken_today=False, min_gap_ok=True)

    def test_help_request_needs_more_silence(self) -> None:
        """「有人知道吗」在群里太快接会显得她一直盯着屏幕。"""
        assert not follow_up_cost_ok(
            self._thread("有人知道吗", minutes=15), spoken_today=False, min_gap_ok=True
        )
        assert follow_up_cost_ok(
            self._thread("有人知道吗", minutes=45), spoken_today=False, min_gap_ok=True
        )
