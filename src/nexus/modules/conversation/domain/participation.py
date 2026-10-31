"""参与决策（规则版）。

原则（见《开发设计思路》7.1）：**先决策，后生成**。
本模块只回答"要不要接、以什么理由接"，**不生成任何文字**。

规则按优先级顺序执行：

0. **发送配额**（这个会话一小时/一天说得太多了）——硬上限，不分被动主动；
1. **直接指向**（私聊 / @我 / 引用我 / 有问题待答）——只受预算限制，
   即使处于静默时段或冷却期也应回应；
2. 冷却中（刚说完，别马上又接）；
3. 静默时段（深夜不主动搭话，但可被唤醒）；
4. 低信息量（"嗯""哦""哈哈"）；
5. 群聊兴趣达标；
6. 其余沉默。

所有输入显式传入（含 ``now`` 与 ``quota``），因此决策是纯函数，可回放、可比较。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from nexus.modules.conversation.domain.autonomy import AutonomyBudget
from nexus.modules.conversation.domain.quiet_hours import QuietHours
from nexus.modules.conversation.domain.send_quota import SendQuotaDecision
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError

_NON_WORD = re.compile(r"[\W_]+", re.UNICODE)

#: 低信息量语料。命中则视为"不值得接"，但**直接指向时该规则不生效**。
_FILLERS = frozenset(
    {
        "嗯",
        "哦",
        "噢",
        "啊",
        "哈",
        "呵",
        "好",
        "好的",
        "行",
        "可以",
        "收到",
        "在",
        "在吗",
        "在么",
        "有人吗",
        "哈哈",
        "呵呵",
        "哈哈哈",
        "ok",
        "okay",
    }
)


def is_low_information(text: str | None) -> bool:
    """文本是否为低信息量（纯表情/纯标点/寒暄词）。"""
    if text is None:
        return False
    normalized = _NON_WORD.sub("", text.strip())
    if not normalized:
        return True
    if len(normalized) <= 1:
        return True
    return normalized.lower() in _FILLERS


class ParticipationReason(StrEnum):
    DIRECT_MESSAGE = "direct_message"
    DIRECT_MENTION = "direct_mention"
    REPLY_TO_AGENT = "reply_to_agent"
    DIRECT_QUESTION = "direct_question"
    INTEREST_MATCH = "interest_match"
    LOW_INFORMATION = "low_information"
    COOLDOWN = "cooldown"
    QUIET_HOURS = "quiet_hours"
    BUDGET_EXHAUSTED = "budget_exhausted"
    NO_SIGNAL = "no_signal"
    #: 被动回复撞上发送配额（一小时/一天发太多了）。与 ``BUDGET_EXHAUSTED``
    #: 是两件事：那个是"这个月花了太多钱"，这个是"这个会话说了太多话"。
    QUOTA_EXCEEDED = "quota_exceeded"
    #: 主动发言被配额或最小间隔拦住。与 ``QUOTA_EXCEEDED`` 分开，因为
    #: 调参时要知道"是它想插嘴但被拦了"还是"对方找它但发太多"。
    PROACTIVE_SUPPRESSED = "proactive_suppressed"

    @property
    def is_directed(self) -> bool:
        """对方是否在直接对 Agent 说话（而不是 Agent 自己去插话）。

        这个区分必须一路传到生成环节：被 @ 了还让模型"自己判断值不值得回"，
        结果就是真机实测那句「@我真的不是肥鱼 你在吗？」被判成
        ``should_send=false``——用户看到的是"它不理我"。
        """
        return self in _DIRECTED_REASONS


_DIRECTED_REASONS = frozenset(
    {
        ParticipationReason.DIRECT_MESSAGE,
        ParticipationReason.DIRECT_MENTION,
        ParticipationReason.REPLY_TO_AGENT,
        ParticipationReason.DIRECT_QUESTION,
    }
)


@dataclass(frozen=True, kw_only=True)
class ParticipationSignal(ValueObject):
    """参与决策的输入信号。由适配器与 World State 共同提供。"""

    message_id: str
    occurred_at: datetime
    text: str | None = None
    is_direct_message: bool = False
    mentioned: bool = False
    replies_to_agent: bool = False
    addressed_to_agent: bool = False
    interest_score: float = 0.0

    @property
    def is_directed(self) -> bool:
        return (
            self.is_direct_message
            or self.mentioned
            or self.replies_to_agent
            or self.addressed_to_agent
        )


@dataclass(frozen=True, kw_only=True)
class ParticipationDecision:
    should_reply: bool
    reason: ParticipationReason
    message_id: str
    estimated_cost: int
    confidence: float


@dataclass(frozen=True, kw_only=True)
class ParticipationConfig(ValueObject):
    #: 主动发言后的静默期。取 20s 而非更短，是因为真实微信通道受
    #: wechatauto 的 rhythm 节流约束（calm 档写动作间隔 6~14s、5 分钟
    #: 内最多 3 次）；平台侧若比它更激进，风控看到的仍是机器节奏。
    #: 直接 @ / 私聊不受此限，见 ParticipationPolicy.decide。
    cooldown_seconds: int = 20
    group_interest_threshold: float = 0.6
    base_cost: int = 5
    cost_per_100_chars: int = 2
    max_cost: int = 30
    quiet_hours: QuietHours | None = None

    def __post_init__(self) -> None:
        for name in ("cooldown_seconds", "base_cost", "cost_per_100_chars", "max_cost"):
            if getattr(self, name) < 0:
                raise InvalidValueError(f"{name} 不能为负", value=getattr(self, name))
        if self.max_cost < self.base_cost:
            raise InvalidValueError("max_cost 不能小于 base_cost")
        if not 0.0 <= self.group_interest_threshold <= 1.0:
            raise InvalidValueError(
                "group_interest_threshold 必须在 [0, 1]",
                value=self.group_interest_threshold,
            )


class ParticipationPolicy:
    """无状态策略对象：同一输入永远得到同一输出。"""

    def __init__(self, config: ParticipationConfig | None = None) -> None:
        self._config = config or ParticipationConfig()

    @property
    def config(self) -> ParticipationConfig:
        return self._config

    def decide(
        self,
        signal: ParticipationSignal,
        state: ConversationState,
        budget: AutonomyBudget,
        now: datetime,
        quota: SendQuotaDecision | None = None,
    ) -> ParticipationDecision:
        """``quota`` 由调用方从发送流水算好再传进来。

        为什么不算在这里：算配额要查库，而本类是纯函数——它一旦读 IO，
        "同一输入同一输出"就不成立了，灰度对比和故障回放都会失效。
        """
        config = self._config
        cost = self.estimate_cost(signal.text)

        # 配额是硬上限，排在最前：回复风暴（模型抽风、重试循环）不分
        # "对方有没有 @ 我"，一律拦。
        if quota is not None and not quota.allowed:
            reason = (
                ParticipationReason.QUOTA_EXCEEDED
                if signal.is_directed
                else ParticipationReason.PROACTIVE_SUPPRESSED
            )
            return self._deny(signal, reason, cost)

        if signal.is_directed:
            if not budget.can_afford(cost):
                return self._deny(signal, ParticipationReason.BUDGET_EXHAUSTED, cost)
            return ParticipationDecision(
                should_reply=True,
                reason=self._direct_reason(signal),
                message_id=signal.message_id,
                estimated_cost=cost,
                confidence=1.0,
            )

        if self._in_cooldown(state, now):
            return self._deny(signal, ParticipationReason.COOLDOWN, cost)

        if self._is_quiet(now):
            return self._deny(signal, ParticipationReason.QUIET_HOURS, cost)

        if is_low_information(signal.text):
            return self._deny(signal, ParticipationReason.LOW_INFORMATION, cost)

        if signal.interest_score >= config.group_interest_threshold:
            if not budget.can_afford(cost):
                return self._deny(signal, ParticipationReason.BUDGET_EXHAUSTED, cost)
            return ParticipationDecision(
                should_reply=True,
                reason=ParticipationReason.INTEREST_MATCH,
                message_id=signal.message_id,
                estimated_cost=cost,
                confidence=min(0.99, signal.interest_score),
            )

        return self._deny(signal, ParticipationReason.NO_SIGNAL, cost)

    # ------------------------------------------------------------------ 内部
    def estimate_cost(self, text: str | None) -> int:
        """按字数估算发言成本。空文本（图片/语音）取基础成本。"""
        config = self._config
        length = 0 if text is None else len(text)
        cost = config.base_cost + (length // 100) * config.cost_per_100_chars
        return min(config.max_cost, cost)

    @staticmethod
    def _direct_reason(signal: ParticipationSignal) -> ParticipationReason:
        if signal.is_direct_message:
            return ParticipationReason.DIRECT_MESSAGE
        if signal.mentioned:
            return ParticipationReason.DIRECT_MENTION
        if signal.replies_to_agent:
            return ParticipationReason.REPLY_TO_AGENT
        return ParticipationReason.DIRECT_QUESTION

    def _in_cooldown(self, state: ConversationState, now: datetime) -> bool:
        action = state.last_agent_action
        if action is None:
            return False
        elapsed = (now - action.occurred_at).total_seconds()
        return elapsed < self._config.cooldown_seconds

    def _is_quiet(self, now: datetime) -> bool:
        quiet = self._config.quiet_hours
        return quiet is not None and quiet.contains(now.hour)

    @staticmethod
    def _deny(
        signal: ParticipationSignal, reason: ParticipationReason, cost: int
    ) -> ParticipationDecision:
        return ParticipationDecision(
            should_reply=False,
            reason=reason,
            message_id=signal.message_id,
            estimated_cost=cost,
            confidence=0.0,
        )
