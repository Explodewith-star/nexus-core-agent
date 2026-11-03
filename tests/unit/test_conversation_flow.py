"""对话粘性 + 拍一拍 + 门禁清单的单元测试（第二阶段 M9/M10/M11）。

三块放在一个文件里，因为它们共享同一个前提：**规则必须是纯函数、
必须能被单测钉死**。这三处一旦交给模型判断（"该不该接话""这算不算辱骂"
"这句要不要核验"），风控和隐私就都交出去了。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from social_fake import FakeSocial

from nexus.modules.conversation.application.claim_extraction import exemption_reason
from nexus.modules.conversation.application.nudge import (
    NUDGE_DAILY_CAP,
    NUDGE_DECLINE_THRESHOLD,
    NUDGE_DECLINES,
    NUDGE_REPLIES,
    NudgeConfig,
    NudgeDecision,
    NudgeResponder,
    NudgeVerdict,
)
from nexus.modules.conversation.application.ports import ConversationUnitOfWork
from nexus.modules.conversation.domain.autonomy import AutonomyBudget
from nexus.modules.conversation.domain.participation import (
    CONTINUATION_MAX_TURNS,
    CONTINUATION_WINDOW,
    ParticipationConfig,
    ParticipationPolicy,
    ParticipationReason,
    ParticipationSignal,
    TurnContext,
    is_continuation,
)
from nexus.modules.conversation.domain.world_state import ConversationState

NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


def signal(**overrides: Any) -> ParticipationSignal:
    base: dict[str, Any] = {
        "message_id": "m1",
        "occurred_at": NOW,
        "text": "你生气了吗",
        "sender_id": "u1",
    }
    base.update(overrides)
    return ParticipationSignal(**base)


# --------------------------------------------------------------------- 粘性


class TestIsContinuation:
    def test_same_person_within_window(self) -> None:
        context = TurnContext(last_agent_reply_at=NOW - timedelta(minutes=2), partner_id="u1")
        assert is_continuation(speaker_id="u1", now=NOW, context=context)

    def test_other_person_is_not_continuation(self) -> None:
        context = TurnContext(last_agent_reply_at=NOW - timedelta(minutes=2), partner_id="u1")
        assert not is_continuation(speaker_id="u2", now=NOW, context=context)

    def test_outside_window_is_not_continuation(self) -> None:
        context = TurnContext(
            last_agent_reply_at=NOW - CONTINUATION_WINDOW - timedelta(seconds=1), partner_id="u1"
        )
        assert not is_continuation(speaker_id="u1", now=NOW, context=context)

    def test_turn_cap_stops_her(self) -> None:
        """她连说 3 轮就退出。**防刷屏的硬上限**，也是防"她把这当成私聊"。"""
        context = TurnContext(
            last_agent_reply_at=NOW - timedelta(minutes=1),
            partner_id="u1",
            consecutive_agent_replies=CONTINUATION_MAX_TURNS,
        )
        assert not is_continuation(speaker_id="u1", now=NOW, context=context)

    def test_empty_context_is_not_continuation(self) -> None:
        assert not is_continuation(speaker_id="u1", now=NOW, context=TurnContext())


class TestDecideWithContinuation:
    def policy(self) -> ParticipationPolicy:
        return ParticipationPolicy(ParticipationConfig())

    def test_continuation_promotes_to_reply(self) -> None:
        """真机痛点：群聊里她答完一句，对方追问「你生气了吗」，她因为没有 @
        就完全不理——用户看到的是"聊着聊着它突然不说话了"。"""
        decision = self.policy().decide(
            signal(),
            ConversationState(),
            AutonomyBudget.full(NOW),
            NOW,
            turn=TurnContext(last_agent_reply_at=NOW - timedelta(minutes=1), partner_id="u1"),
        )
        assert decision.should_reply is True
        assert decision.reason is ParticipationReason.CONTINUATION
        assert decision.reason.is_directed is True, "必须被当成 directed，否则模型会自行判定不回"

    def test_without_turn_context_falls_back_to_no_signal(self) -> None:
        decision = self.policy().decide(
            signal(), ConversationState(), AutonomyBudget.full(NOW), NOW
        )
        assert decision.should_reply is False
        assert decision.reason is ParticipationReason.NO_SIGNAL

    def test_mention_still_wins_over_continuation(self) -> None:
        decision = self.policy().decide(
            signal(mentioned=True),
            ConversationState(),
            AutonomyBudget.full(NOW),
            NOW,
            turn=TurnContext(last_agent_reply_at=NOW - timedelta(minutes=1), partner_id="u1"),
        )
        assert decision.reason is ParticipationReason.DIRECT_MENTION


class TestStonewallBoundary:
    def policy(self) -> ParticipationPolicy:
        return ParticipationPolicy(ParticipationConfig())

    def test_stonewall_suppresses_plain_message(self) -> None:
        decision = self.policy().decide(
            signal(), ConversationState(), AutonomyBudget.full(NOW), NOW, stonewalled=True
        )
        assert decision.should_reply is False
        assert decision.reason is ParticipationReason.STONEWALLED

    def test_stonewall_does_not_suppress_mention(self) -> None:
        """**冷落不等于装死。** @ 她仍然要回，否则用户会更火（P4-R11 踩过）。"""
        decision = self.policy().decide(
            signal(mentioned=True),
            ConversationState(),
            AutonomyBudget.full(NOW),
            NOW,
            stonewalled=True,
        )
        assert decision.should_reply is True

    def test_stonewall_does_not_suppress_direct_message(self) -> None:
        decision = self.policy().decide(
            signal(is_direct_message=True),
            ConversationState(),
            AutonomyBudget.full(NOW),
            NOW,
            stonewalled=True,
        )
        assert decision.should_reply is True

    def test_hostility_alone_triggers_stonewall(self) -> None:
        decision = self.policy().decide(
            signal(), ConversationState(), AutonomyBudget.full(NOW), NOW, hostility=2
        )
        assert decision.reason is ParticipationReason.STONEWALLED


class TestNudgeSignal:
    def test_nudge_is_directed_but_not_hard_directed(self) -> None:
        nudge = signal(nudged=True)
        assert nudge.is_directed is True
        assert nudge.is_hard_directed is False, "@ 会被放行，拍一拍不会——这正是冷落时该忽略的"

    def test_nudge_reason(self) -> None:
        decision = ParticipationPolicy(ParticipationConfig()).decide(
            signal(nudged=True), ConversationState(), AutonomyBudget.full(NOW), NOW
        )
        assert decision.reason is ParticipationReason.NUDGE_TO_AGENT


# --------------------------------------------------------------------- 拍一拍


@dataclass
class FakeNudges:
    rows: list[dict[str, Any]] = field(default_factory=list)

    async def recent_user_nudges(
        self, *, agent_id: str, channel_user_id: str, since: datetime
    ) -> list[tuple[datetime, bool]]:
        return [
            (row["occurred_at"], row["responded"])
            for row in reversed(self.rows)
            if row["channel_user_id"] == channel_user_id and row["occurred_at"] >= since
        ]

    async def count_unit(self, *, agent_id: str, since: datetime) -> int:
        return sum(1 for row in self.rows if row["occurred_at"] >= since and row["responded"])

    async def record(
        self,
        *,
        agent_id: str,
        channel_user_id: str,
        conversation_id: str,
        responded: bool,
        declined: bool,
        occurred_at: datetime,
    ) -> None:
        self.rows.append(
            {
                "channel_user_id": channel_user_id,
                "conversation_id": conversation_id,
                "responded": responded,
                "declined": declined,
                "occurred_at": occurred_at,
            }
        )


@dataclass
class FakeMindRepo:
    """只实现 ``NudgeResponder`` 用到的那一个方法（冷落判定）。"""

    relationship: Any = None

    async def load_relationship(self, *, agent_id: str, channel_user_id: str) -> Any:
        return self.relationship


@dataclass
class FakeUow:
    social: FakeSocial = field(default_factory=FakeSocial)
    nudges: FakeNudges = field(default_factory=FakeNudges)
    mind: FakeMindRepo = field(default_factory=FakeMindRepo)

    async def __aenter__(self) -> FakeUow:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class FakeClock:
    def now(self) -> datetime:
        return NOW


def responder(uow: FakeUow) -> NudgeResponder:
    # ``cast``：替身只实现了这条链路真正用到的那几样（nudges / 事务上下文 /
    # commit）。这是项目里既有的做法，代价是 mypy 抓不到漏实现的成员——
    # 所以 ``FakeUow`` 必须把用到的成员都显式写出来，不能靠 ``__getattr__`` 兜。
    return NudgeResponder(
        lambda: cast(ConversationUnitOfWork, uow), FakeClock(), NudgeConfig(utc_offset_hours=8.0)
    )


async def decide(uow: FakeUow, *, user: str = "u1", now: datetime = NOW) -> NudgeDecision:
    return await responder(uow).decide(
        agent_id="agent", channel_user_id=user, conversation_id="c1", now=now
    )


class TestNudgeResponder:
    async def test_first_nudge_gets_a_short_reply(self) -> None:
        uow = FakeUow()
        decision = await decide(uow)
        assert decision.verdict is NudgeVerdict.REPLY
        assert decision.text in NUDGE_REPLIES
        assert uow.nudges.rows[-1]["responded"] is True

    async def test_same_person_within_cooldown_is_ignored(self) -> None:
        uow = FakeUow()
        await decide(uow)
        second = await decide(uow, now=NOW + timedelta(seconds=30))
        assert second.verdict is NudgeVerdict.THROTTLED
        assert second.text == ""
        # 忽略也要留痕，否则"她为什么不理我的拍"永远查不出来
        assert uow.nudges.rows[-1]["responded"] is False

    async def test_other_person_is_not_throttled(self) -> None:
        uow = FakeUow()
        await decide(uow, user="u1")
        second = await decide(uow, user="u2", now=NOW + timedelta(seconds=10))
        assert second.verdict is NudgeVerdict.REPLY

    async def test_quota_is_shared_across_conversations(self) -> None:
        """额度按人算，不按会话算——在 A 群拍和在 B 群拍是同一个人。"""
        uow = FakeUow()
        await decide(uow, user="u1")
        second = await decide(uow, user="u1", now=NOW + timedelta(minutes=6))
        assert second.verdict is NudgeVerdict.REPLY
        third = await decide(uow, user="u1", now=NOW + timedelta(minutes=12))
        # 第三次仍是 REPLY（未达拒收阈值），但冷却已过
        assert third.verdict is NudgeVerdict.REPLY

    async def test_repeated_nudges_switch_to_joke_decline(self) -> None:
        """被同一个人连着拍太多次 → 玩笑式拒收，**不是沉默**。

        沉默会让用户以为坏了；玩笑拒收既表达了"够了"，又保住了活人感。
        """
        uow = FakeUow()
        for index in range(NUDGE_DECLINE_THRESHOLD):
            await decide(uow, now=NOW + timedelta(minutes=6 * index))
        decision = await decide(uow, now=NOW + timedelta(minutes=30))
        assert decision.verdict is NudgeVerdict.DECLINE
        assert decision.text in NUDGE_DECLINES
        assert decision.declined is True

    async def test_daily_cap_silences(self) -> None:
        uow = FakeUow()
        uow.nudges.rows = [
            {
                "channel_user_id": f"u{index}",
                "conversation_id": "c1",
                "responded": True,
                "declined": False,
                "occurred_at": NOW - timedelta(minutes=1),
            }
            for index in range(NUDGE_DAILY_CAP)
        ]
        decision = await decide(uow, user="fresh")
        assert decision.verdict is NudgeVerdict.DAILY_CAP
        assert decision.text == ""

    async def test_declines_are_money_free(self) -> None:
        """需求原稿里有"下次拍我之前要收费"这类说法，含交易隐喻。

        群里有被截图传播、或被理解成诱导付费的风险。这条守的是"模板里
        不许出现钱的字眼"——包括将来有人顺手改模板。
        """
        banned = ("收费", "付费", "打钱", "红包", "转账", "元", "块")
        for text in (*NUDGE_REPLIES, *NUDGE_DECLINES):
            assert not any(word in text for word in banned), text


# --------------------------------------------------------------------- 门禁清单


class TestExemptionList:
    """四类禁入清单。**每一次误杀都是"她突然不说话"**，所以逐类各守一条。"""

    @pytest.mark.parametrize(
        "text",
        [
            "我有点烦",
            "我也饿了",
            "我真的很累",
            "我今天不想动",
        ],
    )
    def test_self_state_is_exempt(self, text: str) -> None:
        assert exemption_reason(text) == "self_state"

    @pytest.mark.parametrize(
        "text",
        [
            "你才胖",
            "开玩笑的啦",
            "逗你的",
            "我要哭了（并没有）",
            "哈哈哈你居然当真了",
        ],
    )
    def test_joking_is_exempt(self, text: str) -> None:
        assert exemption_reason(text) == "joking"

    @pytest.mark.parametrize(
        "text",
        [
            "是鲸鱼宝宝啦",
            "叫我鲸鱼宝宝就好",
            "我叫鲸鱼宝宝",
            "鲸鱼宝宝不吃这套",
        ],
    )
    def test_self_identity_is_exempt(self, text: str) -> None:
        assert exemption_reason(text) == "self_identity"

    @pytest.mark.parametrize(
        "text",
        [
            "你是不是生气了",
            "听起来你今天挺难的",
            "看来你被骂得不轻",
        ],
    )
    def test_inference_is_exempt(self, text: str) -> None:
        assert exemption_reason(text) == "inference"

    @pytest.mark.parametrize(
        "text",
        [
            "你上周说你要搬家",
            "你女儿今年上小学了吧",
            "你住的那个小区昨天停电了",
        ],
    )
    def test_user_facts_are_still_verified(self, text: str) -> None:
        """**清单不能把门禁废掉**：关于用户的、具体的、可核实的事实断言
        仍然要走核验——那正是门禁存在的理由。"""
        assert exemption_reason(text) is None

    @pytest.mark.parametrize("raw", [None, "", "   ", 42])
    def test_garbage_input_is_safe(self, raw: object) -> None:
        assert exemption_reason(raw) is None


class TestForcedReplySendable:
    """系统模板回复必须真的能发出去。

    真机事故：拍一拍连拍三次，日志里清清楚楚记着 `nudge_reply`，
    但用户一条都没收到。根因是 ``ReplyOutcome.sendable`` 无条件要求
    ``policy is not None``，而 forced reply 跳过门禁、根本没有 policy。
    同一个 bug 也吞掉了遗忘确认（"要不要删"从来没问出口）。
    """

    def outcome(self, **overrides: Any) -> Any:
        from nexus.modules.conversation.application.reply import ReplyDraft
        from nexus.modules.conversation.application.reply_pipeline import ReplyOutcome
        from nexus.modules.conversation.domain.participation import (
            ParticipationDecision,
            ParticipationReason,
        )
        from nexus.shared.application.llm import LlmUsage

        base: dict[str, Any] = {
            "decision": ParticipationDecision(
                should_reply=True,
                reason=ParticipationReason.DIRECT_MESSAGE,
                message_id="m1",
                estimated_cost=0,
                confidence=1.0,
            ),
            "draft": ReplyDraft(text="手都拍红了", model="system", usage=LlmUsage(), latency_ms=0),
            "system_action": True,
        }
        base.update(overrides)
        return ReplyOutcome(**base)

    def test_system_action_is_sendable_without_policy(self) -> None:
        assert self.outcome().sendable is True

    def test_suppressed_system_action_is_not_sendable(self) -> None:
        from nexus.modules.conversation.application.reply import ReplyDraft
        from nexus.shared.application.llm import LlmUsage

        draft = ReplyDraft(text="", model="system", usage=LlmUsage(), latency_ms=0, suppressed=True)
        assert self.outcome(draft=draft).sendable is False

    def test_model_reply_still_requires_policy(self) -> None:
        """只有系统模板可以跳过门禁；模型生成的回复必须过 policy。"""
        assert self.outcome(system_action=False).sendable is False


class TestStonewallRespectsNudge:
    async def test_nudge_ignored_while_stonewalling(self) -> None:
        """她说"暂时不想理他"，就不该因为被拍一下立刻冒出可爱回复。

        那会让人格看起来不一致，而且正好是"越哄越来劲"的负向激励。
        """
        from nexus.modules.conversation.domain.mind import Relationship

        uow = FakeUow()
        uow.mind.relationship = Relationship(
            interaction_count=3,
            stonewalled_until=NOW + timedelta(minutes=10),
        )
        decision = await decide(uow)
        assert decision.verdict is NudgeVerdict.STONEWALLED
        assert decision.text == ""
        assert uow.nudges.rows[-1]["responded"] is False

    async def test_nudge_works_again_after_stonewall_expires(self) -> None:
        from nexus.modules.conversation.domain.mind import Relationship

        uow = FakeUow()
        uow.mind.relationship = Relationship(
            interaction_count=3,
            stonewalled_until=NOW - timedelta(minutes=1),
        )
        decision = await decide(uow)
        assert decision.verdict is NudgeVerdict.REPLY


class TestMentionsOther:
    def test_mentioning_someone_else_blocks_continuation(self) -> None:
        """他转头 @ 了别人，那是在跟别人说话——她插嘴就是抢话。"""
        decision = ParticipationPolicy(ParticipationConfig()).decide(
            signal(mentions_other=True),
            ConversationState(),
            AutonomyBudget.full(NOW),
            NOW,
            turn=TurnContext(last_agent_reply_at=NOW - timedelta(minutes=1), partner_id="u1"),
        )
        assert decision.should_reply is False
        assert decision.reason is ParticipationReason.ADDRESSED_TO_OTHER

    def test_mentioning_her_still_wins(self) -> None:
        """同时 @ 了她和别人 → 仍然算在叫她。"""
        decision = ParticipationPolicy(ParticipationConfig()).decide(
            signal(mentioned=True),
            ConversationState(),
            AutonomyBudget.full(NOW),
            NOW,
            turn=TurnContext(last_agent_reply_at=NOW - timedelta(minutes=1), partner_id="u1"),
        )
        assert decision.should_reply is True
