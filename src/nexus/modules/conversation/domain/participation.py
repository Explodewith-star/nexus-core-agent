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
from datetime import datetime, timedelta
from enum import StrEnum

from nexus.modules.conversation.domain.autonomy import AutonomyBudget
from nexus.modules.conversation.domain.quiet_hours import QuietHours
from nexus.modules.conversation.domain.send_quota import QuotaReason, SendQuotaDecision
from nexus.modules.conversation.domain.world_state import TURN_OBLIGATION_WINDOW, ConversationState
from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError

#: 只属于"主动开口"这一侧的配额理由。被动上限（``HOURLY_LIMIT`` /
#: ``DAILY_LIMIT``）不在其中——那是回复风暴的硬闸，什么消息都得让路。
_PROACTIVE_QUOTA_REASONS = frozenset(
    {
        QuotaReason.PROACTIVE_DAILY_LIMIT,
        QuotaReason.PROACTIVE_TOO_SOON,
        QuotaReason.PROACTIVE_GLOBAL_LIMIT,
    }
)

#: 自发发言的短/中窗口触顶。单独判，因为它的答案不是"今天别再开口"，
#: 而是"这一分钟别再说"——记录成独立机器码才看得出来该调哪个数。
_AMBIENT_QUOTA_REASONS = frozenset(
    {
        QuotaReason.AMBIENT_BURST_LIMIT,
        QuotaReason.AMBIENT_WINDOW_LIMIT,
    }
)

_NON_WORD = re.compile(r"[\W_]+", re.UNICODE)
_MEDIA_PLACEHOLDER = re.compile(
    r"(?:\s*\[(?:链接|卡片|文件|名片|视频|图片|语音|表情|位置|红包|通话|系统消息)\]\s*)+"
)


def is_media_placeholder(text: str | None) -> bool:
    return text is not None and _MEDIA_PLACEHOLDER.fullmatch(text) is not None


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
    if not normalized or is_media_placeholder(text):
        return True
    if len(normalized) <= 1:
        return True
    return normalized.lower() in _FILLERS


class ParticipationReason(StrEnum):
    GROUP_PAUSED = "group_paused"
    GROUP_RESUMED = "group_resumed"
    ADDRESSED_TO_OTHER = "addressed_to_other"
    CONTINUATION_LIMIT = "continuation_limit"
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
    ACCESS_DENIED = "access_denied"
    #: **对话延续**（第二阶段新增）：她刚回过这个人，他接着说 → 该她。
    #:
    #: 真机实测的痛点：群里她答完一句，对方继续追问「你生气了吗」，她因为
    #: 没有 @ 就完全不理——用户看到的是"聊着聊着它突然不说话了"。
    #: 邻接对（adjacency pair）上，她刚回答过的人就是相关的下一说话人。
    #:
    #: **归入 directed**：如果只当弱信号交给模型判断"要不要插话"，
    #: 它会在该接的时候判 `should_send=false`（W3 踩过的老坑）。
    #: 风控由配额、连轮上限（3）与通道 rhythm 三层负责，不靠模型自觉。
    CONTINUATION = "continuation"
    #: 被拍一拍（``message.patted`` 且目标是她）。**不生成内容，走模板短回应**：
    #: 拍一拍是高频轻动作，为它每次调一次模型不值得，也不像人。
    NUDGE_TO_AGENT = "nudge_to_agent"
    #: 极端言行（辱骂/威胁）触发的暂时冷落。**只抑制非硬指向的消息**——
    #: @ 她、引用她、私聊仍然要回，否则就是"装死"，比不理更让人火。
    STONEWALLED = "stonewalled"
    #: 被动回复撞上发送配额（一小时/一天发太多了）。与 ``BUDGET_EXHAUSTED``
    #: 是两件事：那个是"这个月花了太多钱"，这个是"这个会话说了太多话"。
    QUOTA_EXCEEDED = "quota_exceeded"
    #: 主动发言被配额或最小间隔拦住。与 ``QUOTA_EXCEEDED`` 分开，因为
    #: 调参时要知道"是它想插嘴但被拦了"还是"对方找它但发太多"。
    PROACTIVE_SUPPRESSED = "proactive_suppressed"
    #: **自发发言**撞上短/中窗口预算（``SendKind.AMBIENT``）：没人点她，
    #: 她本来会接这句，但刚刚才在同一个群说过话。
    #:
    #: 与 ``PROACTIVE_SUPPRESSED`` 分开：那个是"一天主动开口的额度用完了"，
    #: 这个是"这一分钟她说得太密"。混在一起调参时会得出相反的结论
    #: ——一个要把额度调大，一个要把间隔调长。
    AMBIENT_LIMIT = "ambient_limit"
    #: **她自己接起一个悬着的话头**（P5）。没有新消息、没人点她，
    #: 是她看见一个话头悬着没人接，自己补了一句。
    #:
    #: 与 ``INTEREST_MATCH`` 的区别是"有没有新消息"：那个是有人刚说话、
    #: 她判断值不值得插；这个是**没有新消息**，她回头看。
    #: 归入非 directed——它计的是主动额度，风控上看待得比被动回复重一个量级。
    FOLLOW_UP = "follow_up"
    #: **历史回填**：这条消息是从微信本地库补写进来的历史，不是实时事件。
    #:
    #: 存在的唯一理由：``chat_actions`` 兼作"这条消息决策过没有"的标记，
    #: 而自动回复靠 ``NOT EXISTS`` 判断。回填时若不写它，30 天前的消息会被
    #: 当成未处理的新消息，她会一条条去回复历史。
    #: 永远不会由参与策略产出，也不属于 directed。
    HISTORY_BACKFILL = "history_backfill"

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
        ParticipationReason.CONTINUATION,
    }
)


#: 对话延续的时间窗：她刚回过这个人，多久之内继续说还算"在跟她聊"。
#:
#: 10 分钟来自实测的群聊节奏（对方追问间隔通常在 1~3 分钟）。太短接不上，
#: 太长会在别人已经换了话题之后突然插一句。
CONTINUATION_WINDOW = TURN_OBLIGATION_WINDOW
#: 她最多连续说几轮。**防刷屏的硬上限**，也是防"她把这当成私聊"。
CONTINUATION_MAX_TURNS = 3


@dataclass(frozen=True, kw_only=True)
class TurnContext(ValueObject):
    """这个会话里"上一轮是谁在跟她说"。由调用方查库算好传进来。

    **不放进 ``ParticipationSignal``**：信号是"这一条消息"的属性，
    而这是"这段对话的历史"，两者的生命周期不同。
    """

    last_agent_reply_at: datetime | None = None
    partner_id: str | None = None
    consecutive_agent_replies: int = 0


def is_continuation(
    *,
    speaker_id: str,
    now: datetime,
    context: TurnContext,
    window: timedelta = CONTINUATION_WINDOW,
    max_turns: int = CONTINUATION_MAX_TURNS,
) -> bool:
    """纯函数：这条消息算不算"她该接着聊"。

    三个条件全部满足才算：同一个说话人、在时间窗内、她还没连说太多轮。
    """
    if context.partner_id is None or context.last_agent_reply_at is None:
        return False
    if speaker_id != context.partner_id:
        return False
    if context.consecutive_agent_replies >= max_turns:
        return False
    return timedelta(0) <= now - context.last_agent_reply_at <= window


class GroupControl(StrEnum):
    PAUSE = "pause"
    RESUME = "resume"


def group_control(text: str | None) -> GroupControl | None:
    """Only whole, explicit requests are controls, never quoted or negated fragments."""
    body = re.sub(r"^(?:@[^\s]+\s+)+", "", (text or "").strip())
    body = body.strip(" \t\r\n，。！？!?~～")
    if re.fullmatch(
        r"(?:你)?(?:先|暂时)?(?:潜水|别插嘴|不要插嘴|别插话|不要插话|别说话|不要说话)"
        r"(?:一下|一会儿|一会)?(?:吧|了)?",
        body,
    ):
        return GroupControl.PAUSE
    if re.fullmatch(r"(?:你)?(?:可以说话了|可以出来了|不用潜水了|回来吧|恢复接话)", body):
        return GroupControl.RESUME
    return None


@dataclass(frozen=True, kw_only=True)
class ParticipationSignal(ValueObject):
    """参与决策的输入信号。由适配器与 World State 共同提供。"""

    message_id: str
    occurred_at: datetime
    text: str | None = None
    sender_id: str | None = None
    """这条消息的发送者。对话延续要拿它和"上一轮的对话对象"比对。

    ``None`` 表示调用方没提供——此时延续判定直接不成立（宁可少接一句，
    也不要在身份不明的情况下把别人的话当接话）。
    """
    is_direct_message: bool = False
    mentioned: bool = False
    replies_to_agent: bool = False
    addressed_to_agent: bool = False
    mentions_other: bool = False
    """这条消息 @ 了**别人**（不是她）。

    **对话延续必须被它打断**：她在跟 A 聊，A 转头 @ 了 B——那是在跟 B 说话，
    她插嘴就是抢话。这条是"不 @ 也能接上"那个功能的必要刹车。
    """
    interest_score: float = 0.0
    nudged: bool = False
    """这条消息是"拍一拍"，且目标是她。"""
    proactive: bool = False
    """这一轮**没有新消息**，是她自己决定接起一个悬着的话头（P5）。

    置 ``True`` 时 ``message_id`` 指向她接的那条旧消息，``text`` 是那条消息
    的正文——生成时要用它当上下文，所以不是空的。
    """

    @property
    def is_directed(self) -> bool:
        return (
            self.is_direct_message
            or self.mentioned
            or self.replies_to_agent
            or self.addressed_to_agent
            or self.nudged
        )

    @property
    def is_hard_directed(self) -> bool:
        """真正的"在叫她"——**不包含拍一拍**。

        区分它是因为 ``stonewalled`` 期间要放行"她必须回"的那几种，
        但拍一拍不属于必须回（那正是她冷落他时应该忽略的）。"""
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
    #: 对话延续的时间窗与连轮上限（第二阶段）。见 ``is_continuation``。
    #: 放进 config 是为了能一键关掉（窗口设 0 即完全退回"只答 @ 她的"）。
    continuation_window: timedelta = CONTINUATION_WINDOW
    continuation_max_turns: int = CONTINUATION_MAX_TURNS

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
        if self.continuation_window < timedelta(0):
            raise InvalidValueError("continuation_window 不能为负")
        if self.continuation_max_turns < 0:
            raise InvalidValueError("continuation_max_turns 不能为负")


#: ``ParticipationPolicy.early_reject`` 可能返回的理由码（闭集）。
#:
#: 单独列出来是为了让"离线统计"与"运行时判定"引用同一份事实：探针按它从
#: ``chat_actions.reason_code`` 数出"本来可以不等延迟就收尾"的决策，而
#: 运行时按同一份清单提前收尾。**两边各写一份清单，一定会漂。**
FAST_REJECT_REASONS: frozenset[ParticipationReason] = frozenset(
    {
        ParticipationReason.GROUP_PAUSED,
        ParticipationReason.ADDRESSED_TO_OTHER,
        ParticipationReason.QUOTA_EXCEEDED,
        ParticipationReason.PROACTIVE_SUPPRESSED,
        ParticipationReason.AMBIENT_LIMIT,
        ParticipationReason.STONEWALLED,
        ParticipationReason.CONTINUATION_LIMIT,
        ParticipationReason.COOLDOWN,
        ParticipationReason.QUIET_HOURS,
        ParticipationReason.LOW_INFORMATION,
    }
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
        *,
        turn: TurnContext | None = None,
        stonewalled: bool = False,
        hostility: int = 0,
    ) -> ParticipationDecision:
        """``quota`` 由调用方从发送流水算好再传进来。

        为什么不算在这里：算配额要查库，而本类是纯函数——它一旦读 IO，
        "同一输入同一输出"就不成立了，灰度对比和故障回放都会失效。

        同理 ``turn`` / ``stonewalled`` / ``hostility`` 都由调用方查好传入。
        """
        config = self._config
        cost = self.estimate_cost(signal.text)

        early = self.early_reject(
            signal,
            state,
            now=now,
            quota=quota,
            turn=turn,
            stonewalled=stonewalled,
            hostility=hostility,
        )
        if early is not None:
            return self._deny(signal, early, cost)

        # 她自己接起悬着的话头（P5）。**配额与冷落照常生效**——
        # 主动开口是最容易被判"机器"的行为，这里不能有特例。
        if signal.proactive:
            if stonewalled or hostility >= 2:
                return self._deny(signal, ParticipationReason.STONEWALLED, cost)
            if self._is_quiet(now):
                return self._deny(signal, ParticipationReason.QUIET_HOURS, cost)
            if is_low_information(signal.text):
                return self._deny(signal, ParticipationReason.LOW_INFORMATION, cost)
            if not budget.can_afford(cost):
                return self._deny(signal, ParticipationReason.BUDGET_EXHAUSTED, cost)
            return ParticipationDecision(
                should_reply=True,
                reason=ParticipationReason.FOLLOW_UP,
                message_id=signal.message_id,
                estimated_cost=cost,
                confidence=0.7,
            )

        continuation = self._continuation(signal, turn, now)

        if signal.is_directed or continuation:
            if not budget.can_afford(cost):
                return self._deny(signal, ParticipationReason.BUDGET_EXHAUSTED, cost)
            return ParticipationDecision(
                should_reply=True,
                reason=(
                    ParticipationReason.CONTINUATION
                    if continuation
                    else self._direct_reason(signal)
                ),
                message_id=signal.message_id,
                estimated_cost=cost,
                confidence=1.0 if not continuation else 0.8,
            )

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

    def early_reject(
        self,
        signal: ParticipationSignal,
        state: ConversationState,
        *,
        now: datetime,
        quota: SendQuotaDecision | None = None,
        turn: TurnContext | None = None,
        stonewalled: bool = False,
        hostility: int = 0,
    ) -> ParticipationReason | None:
        """**不需要等待、也不需要聚合**就能定论的"不接"。

        :meth:`decide` 做的就是"先调它，命中就返回"，所以两者不可能漂移——
        想改判定顺序只需要改这一处。

        **为什么需要它**：``think_delay`` 模拟的是"看到消息、想一下再回"，而一条
        最终判为"不接"的消息**没有任何观察者**能看到那段延迟。2026-11-20 实测：
        40 分钟里 239 次决策中有 122 条是明确不讲话的，每条仍占着单会话 lane
        平均 11.3 秒，把后面 @ 她的消息压到 4~9 分钟后才轮到——那才是
        "一直往上回历史消息"的真正成因，而不是"她回了太多"。

        这里只收**只看这一条消息自身与会话状态**就能判的拒绝；任何依赖
        "对方接下来还会说什么"（聚合）或"她对这句话有没有兴趣"（embedding）
        的判定都不在这里，它们必须走完整流程。
        """
        if (
            state.group_paused_until is not None
            and now < state.group_paused_until
            and not signal.is_hard_directed
        ):
            return ParticipationReason.GROUP_PAUSED
        if signal.mentions_other and not signal.is_hard_directed:
            return ParticipationReason.ADDRESSED_TO_OTHER

        # 配额是硬上限，排在最前：回复风暴（模型抽风、重试循环）不分
        # "对方有没有 @ 我"，一律拦。
        #
        # 但主动额度只管"没人点她时她要不要开口"。**一条其实是在跟她说话的消息
        # 不能栽在主动额度上**：``produce_response`` 会在"这是她在等对方的答案"
        # 时补上 ``addressed_to_agent``，而配额更早一步按"没人点她"记成了主动账。
        # 实测这条错账把「回答她的问题」判成 ``quota_exceeded`` 整条丢掉
        # （2026-11-16 一天 7 条），用户看到的是"我问了它不回"。
        # 放行的只是主动额度：被动上限照旧生效，刷屏仍然拦。
        proactive_axis_mismatch = (
            signal.is_directed and quota is not None and (quota.reason in _PROACTIVE_QUOTA_REASONS)
        )
        if quota is not None and not quota.allowed and not proactive_axis_mismatch:
            if quota.reason in _AMBIENT_QUOTA_REASONS:
                return ParticipationReason.AMBIENT_LIMIT
            return (
                ParticipationReason.QUOTA_EXCEEDED
                if signal.is_directed
                else ParticipationReason.PROACTIVE_SUPPRESSED
            )

        # 主动开口是"没有消息在等"的路径，它的静默/冷落/预算有自己的顺序，
        # 交给 ``decide`` 的 proactive 分支，不在这里判。
        if signal.proactive:
            return None

        # 极端言行触发的暂时冷落。**只拦非硬指向的消息**：
        # @ 她、引用她、私聊仍然要回——冷落不等于装死。
        if (stonewalled or hostility >= 2) and not signal.is_hard_directed:
            return ParticipationReason.STONEWALLED

        if signal.is_directed or self._continuation(signal, turn, now):
            return None

        if self._continuation_limit(signal, turn, now):
            return ParticipationReason.CONTINUATION_LIMIT
        if self._in_cooldown(state, now):
            return ParticipationReason.COOLDOWN
        if self._is_quiet(now):
            return ParticipationReason.QUIET_HOURS
        if is_low_information(signal.text):
            return ParticipationReason.LOW_INFORMATION
        return None

    # ------------------------------------------------------------------ 内部
    def _continuation(
        self,
        signal: ParticipationSignal,
        turn: TurnContext | None,
        now: datetime,
    ) -> bool:
        """对话延续：她刚回过这个人，他接着说。**归入 directed**。

        ``mentions_other`` 时必须失效：他转头 @ 了别人，那是在跟别人说话。
        """
        return (
            turn is not None
            and not signal.is_directed
            and not signal.mentions_other
            and not is_media_placeholder(signal.text)
            and is_continuation(
                speaker_id=signal.sender_id or "",
                now=now,
                context=turn,
                window=self._config.continuation_window,
                max_turns=self._config.continuation_max_turns,
            )
        )

    def _continuation_limit(
        self,
        signal: ParticipationSignal,
        turn: TurnContext | None,
        now: datetime,
    ) -> bool:
        """她连着说了太多轮，这一句该沉默了。"""
        config = self._config
        return (
            turn is not None
            and signal.sender_id == turn.partner_id
            and turn.consecutive_agent_replies >= config.continuation_max_turns
            and turn.last_agent_reply_at is not None
            and timedelta(0) <= now - turn.last_agent_reply_at <= config.continuation_window
        )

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
        if signal.nudged:
            return ParticipationReason.NUDGE_TO_AGENT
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
