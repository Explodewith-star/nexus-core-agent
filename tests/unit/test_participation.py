"""参与决策的规则顺序测试。

每个用例都显式断言"为什么接/为什么不接"，因为 reason 会进入审计链——
以后回看"它当时为什么说话"，靠的就是这个字段。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from nexus.modules.conversation.domain.autonomy import AutonomyBudget, AutonomyRules
from nexus.modules.conversation.domain.participation import (
    FAST_REJECT_REASONS,
    GroupControl,
    ParticipationConfig,
    ParticipationPolicy,
    ParticipationReason,
    ParticipationSignal,
    TurnContext,
    group_control,
    is_continuation,
    is_low_information,
)
from nexus.modules.conversation.domain.quiet_hours import QuietHours
from nexus.modules.conversation.domain.send_quota import QuotaReason, SendQuotaDecision
from nexus.modules.conversation.domain.world_state import (
    AgentAction,
    ConversationState,
)
from nexus.shared.application.clock import BEIJING

T0 = datetime(2026, 10, 30, 12, 0, tzinfo=BEIJING)
EMPTY = ConversationState()
RICH = AutonomyBudget.full(T0, AutonomyRules(max_energy=100))


@pytest.mark.parametrize(
    "text", ["你先潜水吧", "别插嘴", "@小鲸鱼\u2005先别说话", "暂时不要插话了"]
)
def test_explicit_whole_group_pause_control(text: str) -> None:
    assert group_control(text) is GroupControl.PAUSE


@pytest.mark.parametrize("text", ["可以说话了", "@小鲸鱼\u2005不用潜水了", "恢复接话"])
def test_explicit_group_resume_control(text: str) -> None:
    assert group_control(text) is GroupControl.RESUME


@pytest.mark.parametrize(
    "text", ["我去潜水了", "他说别插嘴", "不要潜水", "你别潜水", "潜水是什么", "“别插嘴”"]
)
def test_discussion_of_pause_is_not_a_control(text: str) -> None:
    assert group_control(text) is None


def test_group_pause_blocks_interest_and_continuation_but_not_explicit_calls() -> None:
    state = ConversationState(group_paused_until=T0 + timedelta(minutes=30))
    policy = ParticipationPolicy()
    turn = TurnContext(last_agent_reply_at=T0, partner_id="u1", consecutive_agent_replies=1)
    for sig in (signal(interest_score=1), signal(sender_id="u1"), signal(proactive=True)):
        decision = policy.decide(sig, state, RICH, T0, turn=turn)
        assert not decision.should_reply
        assert decision.reason is ParticipationReason.GROUP_PAUSED
    for sig in (
        signal(mentioned=True),
        signal(replies_to_agent=True),
        signal(is_direct_message=True),
    ):
        assert policy.decide(sig, state, RICH, T0).should_reply
    assert policy.decide(
        signal(interest_score=1), state, RICH, T0 + timedelta(minutes=30)
    ).should_reply


def test_group_pause_does_not_block_an_explicitly_addressed_question() -> None:
    state = ConversationState(group_paused_until=T0 + timedelta(minutes=30))

    decision = ParticipationPolicy().decide(signal(addressed_to_agent=True), state, RICH, T0)

    assert decision.should_reply
    assert decision.reason is ParticipationReason.DIRECT_QUESTION


def test_third_dialogue_turn_cannot_restart_as_interest() -> None:
    turn = TurnContext(last_agent_reply_at=T0, partner_id="u1", consecutive_agent_replies=3)
    policy = ParticipationPolicy()
    result = policy.decide(signal(sender_id="u1", interest_score=1), EMPTY, RICH, T0, turn=turn)
    assert result.reason is ParticipationReason.CONTINUATION_LIMIT
    assert not result.should_reply
    assert policy.decide(
        signal(sender_id="u1", mentioned=True), EMPTY, RICH, T0, turn=turn
    ).should_reply


def test_other_recipient_blocks_even_high_interest_but_explicit_self_mention_wins() -> None:
    policy = ParticipationPolicy()
    result = policy.decide(signal(mentions_other=True, interest_score=1), EMPTY, RICH, T0)
    assert result.reason is ParticipationReason.ADDRESSED_TO_OTHER
    assert not result.should_reply
    assert policy.decide(signal(mentions_other=True, mentioned=True), EMPTY, RICH, T0).should_reply


def test_future_agent_reply_cannot_authorize_continuation() -> None:
    assert not is_continuation(
        speaker_id="u1",
        now=T0,
        context=TurnContext(last_agent_reply_at=T0 + timedelta(seconds=1), partner_id="u1"),
    )


def test_bare_link_does_not_continue_a_group_thread_without_explicit_address() -> None:
    turn = TurnContext(last_agent_reply_at=T0, partner_id="u1", consecutive_agent_replies=1)
    policy = ParticipationPolicy()
    link = signal(text="[链接]", sender_id="u1", interest_score=1)

    assert policy.decide(link, EMPTY, RICH, T0, turn=turn).reason is (
        ParticipationReason.LOW_INFORMATION
    )
    assert (
        policy.decide(
            signal(text="[链接]", sender_id="u1", mentioned=True), EMPTY, RICH, T0, turn=turn
        ).reason
        is ParticipationReason.DIRECT_MENTION
    )


def signal(**overrides: object) -> ParticipationSignal:
    base: dict[str, object] = {
        "message_id": "m1",
        "occurred_at": T0,
        "text": "今天服务器又挂了，帮忙看看",
    }
    base.update(overrides)
    return ParticipationSignal(**base)  # type: ignore[arg-type]


def decide(
    policy: ParticipationPolicy,
    sig: ParticipationSignal,
    *,
    state: ConversationState = EMPTY,
    budget: AutonomyBudget = RICH,
    now: datetime = T0,
) -> ParticipationReason:
    return policy.decide(sig, state, budget, now).reason


# --------------------------------------------------------------------- 直接指向


def test_direct_message_always_replies() -> None:
    reason = decide(ParticipationPolicy(), signal(is_direct_message=True))

    assert reason is ParticipationReason.DIRECT_MESSAGE


def test_mention_replies() -> None:
    assert (
        decide(ParticipationPolicy(), signal(mentioned=True)) is ParticipationReason.DIRECT_MENTION
    )


def test_quote_reply_to_agent() -> None:
    reason = decide(ParticipationPolicy(), signal(replies_to_agent=True))

    assert reason is ParticipationReason.REPLY_TO_AGENT


def test_pending_question_is_direct() -> None:
    reason = decide(ParticipationPolicy(), signal(addressed_to_agent=True))

    assert reason is ParticipationReason.DIRECT_QUESTION


def test_direct_mention_beats_low_information() -> None:
    reason = decide(ParticipationPolicy(), signal(text="嗯", mentioned=True))

    assert reason is ParticipationReason.DIRECT_MENTION


def test_direct_overrides_quiet_hours_and_cooldown() -> None:
    policy = ParticipationPolicy(
        ParticipationConfig(quiet_hours=QuietHours(start_hour=0, end_hour=23))
    )
    state = ConversationState(
        last_agent_action=AgentAction(kind="reply", occurred_at=T0 - timedelta(seconds=2))
    )

    assert decide(policy, signal(mentioned=True), state=state) is ParticipationReason.DIRECT_MENTION


def test_direct_but_budget_exhausted() -> None:
    poor = AutonomyBudget(energy=1, last_refill_at=T0)

    assert (
        decide(ParticipationPolicy(), signal(mentioned=True), budget=poor)
        is ParticipationReason.BUDGET_EXHAUSTED
    )


# --------------------------------------------------------------------- 非直接指向


def test_cooldown_blocks_group_chatter() -> None:
    state = ConversationState(
        last_agent_action=AgentAction(kind="reply", occurred_at=T0 - timedelta(seconds=3))
    )

    assert decide(ParticipationPolicy(), signal(), state=state) is ParticipationReason.COOLDOWN


def test_cooldown_expires() -> None:
    state = ConversationState(
        last_agent_action=AgentAction(kind="reply", occurred_at=T0 - timedelta(seconds=30))
    )
    policy = ParticipationPolicy(ParticipationConfig(group_interest_threshold=0.9))

    assert decide(policy, signal(), state=state) is ParticipationReason.NO_SIGNAL


def test_quiet_hours_block_until_directed() -> None:
    policy = ParticipationPolicy(
        ParticipationConfig(quiet_hours=QuietHours(start_hour=22, end_hour=8))
    )
    night = T0.replace(hour=23)

    assert decide(policy, signal(occurred_at=night), now=night) is ParticipationReason.QUIET_HOURS


def test_beijing_noon_is_outside_quiet_hours() -> None:
    policy = ParticipationPolicy(
        ParticipationConfig(
            quiet_hours=QuietHours(start_hour=23, end_hour=8),
            group_interest_threshold=0.5,
        )
    )
    noon = datetime(2026, 10, 30, 12, 0, tzinfo=BEIJING)

    assert (
        decide(
            policy,
            signal(text="中午吃火锅算了", interest_score=0.8),
            now=noon,
        )
        is ParticipationReason.INTEREST_MATCH
    )


def test_low_information_in_group() -> None:
    assert decide(ParticipationPolicy(), signal(text="哈哈")) is ParticipationReason.LOW_INFORMATION


def test_interest_match_wins_when_threshold_met() -> None:
    policy = ParticipationPolicy(ParticipationConfig(group_interest_threshold=0.5))

    assert (
        decide(policy, signal(text="这个编译器优化太离谱了", interest_score=0.8))
        is ParticipationReason.INTEREST_MATCH
    )


def test_no_signal_when_below_threshold() -> None:
    policy = ParticipationPolicy(ParticipationConfig(group_interest_threshold=0.9))

    assert (
        decide(policy, signal(text="今天天气不错", interest_score=0.2))
        is ParticipationReason.NO_SIGNAL
    )


def test_interest_match_requires_budget() -> None:
    poor = AutonomyBudget(energy=2, last_refill_at=T0)
    policy = ParticipationPolicy(ParticipationConfig(group_interest_threshold=0.5))

    assert (
        decide(policy, signal(text="编译器的寄存器分配问题", interest_score=0.9), budget=poor)
        is ParticipationReason.BUDGET_EXHAUSTED
    )


# --------------------------------------------------------------------- 成本估算


def test_cost_grows_with_length() -> None:
    policy = ParticipationPolicy(
        ParticipationConfig(base_cost=5, cost_per_100_chars=2, max_cost=30)
    )

    assert policy.estimate_cost(None) == 5
    assert policy.estimate_cost("短") == 5
    assert policy.estimate_cost("字" * 150) == 7
    assert policy.estimate_cost("字" * 5000) == 30


def test_decision_carries_cost_and_confidence() -> None:
    decision = ParticipationPolicy().decide(signal(mentioned=True), EMPTY, RICH, T0)

    assert decision.estimated_cost == 5
    assert decision.confidence == 1.0
    assert decision.message_id == "m1"


# --------------------------------------------------------------------- 低信息量判定


@pytest.mark.parametrize("text", ["嗯", "哦", "？", "。。。", "  ", "哈哈", "OK"])
def test_low_information_examples(text: str) -> None:
    assert is_low_information(text) is True


@pytest.mark.parametrize(
    "text", ["今天服务器又挂了", "为什么我的进程 OOM 了", "嗯嗯，不过还有个问题"]
)
def test_high_information_examples(text: str) -> None:
    assert is_low_information(text) is False


def test_none_text_is_not_low_information() -> None:
    assert is_low_information(None) is False


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (ParticipationReason.DIRECT_MESSAGE, True),
        (ParticipationReason.DIRECT_MENTION, True),
        (ParticipationReason.REPLY_TO_AGENT, True),
        (ParticipationReason.DIRECT_QUESTION, True),
        (ParticipationReason.INTEREST_MATCH, False),
        (ParticipationReason.NO_SIGNAL, False),
    ],
)
def test_is_directed_only_for_reasons_aimed_at_the_agent(
    reason: ParticipationReason, expected: bool
) -> None:
    assert reason.is_directed is expected


# ------------------------------------------------------------------ 发送配额
def deny_quota() -> SendQuotaDecision:
    return SendQuotaDecision(
        allowed=False, reason=QuotaReason.HOURLY_LIMIT, used_hourly=3, used_daily=3, limit=3
    )


def test_quota_blocks_even_a_direct_mention() -> None:
    """配额是硬上限：被 @ 也要拦。

    回复风暴（模型抽风、重试循环）不分"对方有没有 @ 我"。
    """
    sig = signal(mentioned=True)

    decision = ParticipationPolicy().decide(sig, EMPTY, RICH, T0, quota=deny_quota())

    assert decision.should_reply is False
    assert decision.reason is ParticipationReason.QUOTA_EXCEEDED


def test_quota_on_ambient_message_is_audited_differently() -> None:
    """主动被拦记 proactive_suppressed，与被动分开——调参要知道是哪一种。"""
    sig = signal(text="这个周末去爬山吧")

    decision = ParticipationPolicy().decide(sig, EMPTY, RICH, T0, quota=deny_quota())

    assert decision.should_reply is False
    assert decision.reason is ParticipationReason.PROACTIVE_SUPPRESSED


def test_proactive_quota_does_not_block_a_message_aimed_at_her() -> None:
    """主动额度只该管"没人点她时要不要开口"。

    实操里 ``produce_response`` 会把"她在等对方答案"的消息补成
    ``addressed_to_agent``，而配额在前一步按"没人点她"记成了主动账。
    若照单全收，回答她的问题会被判 ``quota_exceeded`` 整条丢掉。
    """
    used_up = SendQuotaDecision(
        allowed=False,
        reason=QuotaReason.PROACTIVE_DAILY_LIMIT,
        used_hourly=1,
        used_daily=1,
        limit=1,
    )
    sig = signal(text="最近在和朋友一起健身房锻炼", addressed_to_agent=True)

    decision = ParticipationPolicy().decide(sig, EMPTY, RICH, T0, quota=used_up)

    assert decision.should_reply is True
    assert decision.reason is ParticipationReason.DIRECT_QUESTION


def test_passive_quota_still_blocks_a_message_aimed_at_her() -> None:
    """被动上限是回复风暴的硬闸，主动额度放行不能顺带把它也放了。"""
    hourly_full = SendQuotaDecision(
        allowed=False,
        reason=QuotaReason.HOURLY_LIMIT,
        used_hourly=300,
        used_daily=300,
        limit=300,
    )
    sig = signal(text="最近在和朋友一起健身房锻炼", addressed_to_agent=True)

    decision = ParticipationPolicy().decide(sig, EMPTY, RICH, T0, quota=hourly_full)

    assert decision.should_reply is False
    assert decision.reason is ParticipationReason.QUOTA_EXCEEDED


def test_allowed_quota_does_not_change_behaviour() -> None:
    allowed = SendQuotaDecision(
        allowed=True, reason=QuotaReason.OK, used_hourly=1, used_daily=1, limit=3
    )
    sig = signal(mentioned=True)

    decision = ParticipationPolicy().decide(sig, EMPTY, RICH, T0, quota=allowed)

    assert decision.should_reply is True
    assert decision.reason is ParticipationReason.DIRECT_MENTION


# ------------------------------------------------------- 提前收尾（fast path）
#
# ``early_reject`` 是"不等待、不聚合就能定论的不接"，运行时会把它的结论放在
# 拟人延迟之前。这里守两件事：① 它绝不与 decide 冲突；② 它只返回闭集里的理由。


def test_early_reject_agrees_with_decide_on_every_matrix_case() -> None:
    """命中 early_reject 时，decide 必须给出同一个拒绝理由。

    两边顺序若漂移，症状会是"日志说这件事不值得接，实际上她还是回了"，
    极难追——所以用一整张矩阵把它们钉在一起。
    """
    policy = ParticipationPolicy(
        ParticipationConfig(quiet_hours=QuietHours(start_hour=1, end_hour=6))
    )
    turn = TurnContext(last_agent_reply_at=T0, partner_id="u1", consecutive_agent_replies=3)
    paused = ConversationState(group_paused_until=T0 + timedelta(minutes=30))
    quiet_now = T0.replace(hour=3)
    quota_full = SendQuotaDecision(
        allowed=False,
        reason=QuotaReason.HOURLY_LIMIT,
        used_hourly=3,
        used_daily=3,
        limit=3,
    )

    cases = [
        (signal(mentions_other=True), EMPTY, T0, None, None, False),
        (signal(), paused, T0, None, None, False),
        (signal(mentioned=True), paused, T0, None, None, False),
        (signal(text="嗯"), EMPTY, T0, None, None, False),
        (signal(text="嗯", mentioned=True), EMPTY, T0, None, None, False),
        (signal(), EMPTY, quiet_now, None, None, False),
        (signal(), EMPTY, T0, quota_full, None, False),
        (signal(), EMPTY, T0, None, turn, False),
        (signal(sender_id="u1"), EMPTY, T0, None, turn, True),
        (signal(), EMPTY, T0, None, None, True),
    ]
    for sig, state, now, quota, ctx, stonewalled in cases:
        early = policy.early_reject(
            sig, state, now=now, quota=quota, turn=ctx, stonewalled=stonewalled
        )
        decision = policy.decide(
            sig, state, RICH, now, quota=quota, turn=ctx, stonewalled=stonewalled
        )
        if early is not None:
            assert decision.should_reply is False
            assert decision.reason is early


def test_early_reject_only_returns_closed_set_reasons() -> None:
    policy = ParticipationPolicy()
    turn = TurnContext(last_agent_reply_at=T0, partner_id="u1", consecutive_agent_replies=3)
    samples = [
        (signal(mentions_other=True), EMPTY, T0, None, None, False),
        (signal(), EMPTY, T0, None, turn, False),
        (signal(text="？"), EMPTY, T0, None, None, False),
        (signal(), EMPTY, T0, None, None, True),
        (signal(mentioned=True), EMPTY, T0, None, None, True),
    ]
    for sig, state, now, quota, ctx, stonewalled in samples:
        early = policy.early_reject(
            sig, state, now=now, quota=quota, turn=ctx, stonewalled=stonewalled
        )
        if early is not None:
            assert early in FAST_REJECT_REASONS


def test_early_reject_leaves_interest_and_directed_to_the_full_path() -> None:
    """兴趣与"看起来像在跟她说话"的判定必须留给完整流程（要聚合、要 embedding）。"""
    policy = ParticipationPolicy()
    assert policy.early_reject(signal(interest_score=1.0), EMPTY, now=T0) is None
    assert policy.early_reject(signal(mentioned=True), EMPTY, now=T0) is None
    assert policy.early_reject(signal(), EMPTY, now=T0) is None
