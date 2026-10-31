"""入站消息 → 回复生成的桥接。

此前系统缺了这一环：通道把 ``CanonicalEvent`` 推到 ``/events`` 之后，
平台只把它**入库**就结束了；``ProduceResponseHandler`` 明明写好了，
却只能靠手工 ``POST /internal/replies`` 触发。于是"有人 @ 它"和
"它回一句"之间没有任何东西连着。

**为什么是扫表，不是在 ``/events`` 里顺手调用**

* 一次 LLM 调用 3~8 秒。在 HTTP 请求里同步等，通道侧的 ``HttpSink``
  必然超时，而且超时后通道会重投——同一条消息被生成两遍；
* ``asyncio.create_task`` 是 fire-and-forget，进程重启就丢，且无法观察；
* 消息本来就落在 ``messages`` 表里，扫表是最省事的可靠队列。
  消息丢了平台不会假装处理过（见 ``PendingMessageQuery`` 的失败方向）。

**为什么"处理过"的判定是 ``chat_actions`` 而不是别的**

那张表每次决策都写一条，**包括 ``no_reply``**。它本来就是"这条我想过
没有"的审计流，复用它既不用建新表，也不会出现"审计说没想过、队列说
处理过了"的两份真相。

**轮询节奏即风控**

``batch_limit`` 默认 1、``interval_seconds`` 默认 3 秒：一次只决定一条，
决定完再睡。真实微信通道受 wechatauto 的 rhythm 约束（calm 档写动作间隔
6~14 秒、5 分钟内最多 3 次），平台侧若比它激进，风控看到的仍是机器节奏。
"""

from __future__ import annotations

import asyncio
import contextlib
import random
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import structlog

from nexus.modules.conversation.application.ports import (
    ConversationHistoryQuery,
    ConversationMemory,
    EpisodicRecall,
    EvidenceItem,
    HistoryCursor,
    HistoryMessage,
    InterestProfile,
    InterestScorer,
    MemoryForgetGate,
    PendingMessage,
    PendingMessageQuery,
    RecalledMessage,
    SendLedgerQuery,
)
from nexus.modules.conversation.application.produce_response import (
    ProduceResponseCommand,
    ProduceResponseHandler,
    reason_code,
)
from nexus.modules.conversation.application.prompt import (
    DEFAULT_PERSONA,
    DIRECT_RULES,
    GROUP_RULES,
    StableBlocks,
)
from nexus.modules.conversation.domain.participation import (
    ParticipationSignal,
    is_low_information,
)
from nexus.modules.conversation.domain.send_quota import (
    SendKind,
    SendQuotaConfig,
    SendQuotaDecision,
    SendQuotaPolicy,
    SendScope,
)
from nexus.modules.conversation.domain.value_objects import ConversationKind, IncomingMessage
from nexus.shared.application.clock import Clock
from nexus.shared.application.result import Err


@dataclass(frozen=True, kw_only=True)
class AutoReplyConfig:
    """桥接策略。

    ``agent_channel_user_id`` 是硬需求而非可选优化：没有它就分不清
    "别人发的"和"我自己发的"，Agent 会把刚说出去的话当新消息再回一遍。
    组合根在它为空的条件下不会构建 worker。
    """

    agent_channel_user_id: str
    lookback_seconds: int = 300
    batch_limit: int = 1
    persona: str = DEFAULT_PERSONA

    group_rules: str = GROUP_RULES
    """群聊人设：答疑为主，只接与工作、技术相关的具体问题。

    群聊里"每条寒暄都接"会刷屏，所以这里故意收窄。
    """

    direct_rules: str = DIRECT_RULES
    """私聊人设：自然对话，寒暄也要接。

    必须与群聊分开。实测：私聊里对方说「晚上好啊」，若沿用群聊那份
    "只回答与工作、技术相关的具体问题"，模型会判定"纯寒暄不值得回复"
    而选择沉默——真人体验是"装死"。这不是模型的问题，是规则写错了场景。
    """

    history_limit: int = 12
    """装配多少条历史消息。0 关闭。

    没有历史时，带指代的问题（"那要是清完还满呢"）模型只能靠猜。
    """

    recall_limit: int = 5
    """额外召回多少条「更早的相关对话」。0 关闭。

    与 ``history_limit`` 是两件事：那个是最近窗口，这个是语义近邻，
    用来捞三天前说过、已经滑出窗口的内容。
    """

    max_chars: int = 400
    """单条回复字数上限（默认场景，通常是私聊）。默认 400 而不是 200：实测
    技术类回答经常撞 200 上限被截断，200 更适合闲聊而不是答疑。"""

    group_max_chars: int = 200
    """群聊的字数上限，必须比私聊短。

    真机实测：群里被问「帮我列一下 redis 内存满了该先看哪几个指标」，模型
    给了 334 字。那不只是"看着像公众号"——通道侧按 4 字/秒模拟打字，
    334 字要等 83~104 秒，撞上 ``TYPING_MAX_SECONDS=90`` 的上限，于是
    **每次长回复都恰好等 90 秒**。固定时长本身就是最强的机器指纹
    （见 ``vendor/wechatauto/rhythm.py``），而且用户会以为它没收到消息。

    起初定 150。评估集实测：150 字时近两成回复被截断（模型压不到 150），
    截断意味着"话说一半"。200 字对应打字 37~62 秒，仍远低于 90 秒上限，
    而截断率显著下降——所以按测量调到 200，而不是按感觉。
    """

    think_delay_seconds: tuple[float, float] = (4.0, 18.0)
    """看到消息到开始生成之间的随机等待。

    这不是仪式感，是风控。实测真人回复延迟在 5~30 秒之间且**每次都不同**，
    而机器是稳定的 2~3 秒——"稳定"本身就是最强的指纹。真实微信通道若以
    固定短延迟回应，等于把"我是程序"写在每条消息的元数据里。

    ``(0.0, 0.0)`` 关闭（测试用）。
    """

    random_seed: int | None = None
    """固定随机种子供测试断言；生产留 None。"""

    quota: SendQuotaConfig = field(default_factory=SendQuotaConfig)
    """发送配额（W2）。默认值见 ``SendQuotaConfig``。

    配成 0 表示"永不发送"，不是"不限"——安全默认值必须是关。
    """

    interest_min_terms: int = 3
    """画像里至少要有几条兴趣词条才计算兴趣分（W4）。

    只有一条"喜欢摄影"就决定要不要插话，等于用一个标签代表一个人。
    """

    def __post_init__(self) -> None:
        if not self.agent_channel_user_id:
            raise ValueError("agent_channel_user_id 不能为空：否则无法区分自己发的消息")
        low, high = self.think_delay_seconds
        if low < 0 or high < low:
            raise ValueError("think_delay_seconds 必须是 (low, high) 且 0 <= low <= high")
        if self.history_limit < 0:
            raise ValueError("history_limit 不能为负")
        if self.recall_limit < 0:
            raise ValueError("recall_limit 不能为负")
        if self.max_chars <= 0:
            raise ValueError("max_chars 必须为正")
        if self.group_max_chars <= 0:
            raise ValueError("group_max_chars 必须为正")

    def rules_for(self, kind: ConversationKind) -> str:
        """按会话类型选人设。私聊与群聊的社交语境完全不同，不能共用一份。"""
        return self.direct_rules if kind is ConversationKind.DIRECT else self.group_rules

    def max_chars_for(self, kind: ConversationKind) -> int:
        """按会话类型选字数上限。群聊必须短，理由见 ``group_max_chars``。"""
        return self.max_chars if kind is ConversationKind.DIRECT else self.group_max_chars


class MonthlyBudgetExceeded:
    """月度成本闸。

    Port 形状刻意只有一个方法：worker 只需要知道"这个月还能不能花钱"，
    不需要认识 ``chat_actions`` 表或成本怎么算。

    检查有间隔（默认 5 分钟）：每条消息都跑一次月度 SUM 等于给每次回复加一次
    聚合查询，而预算本来就是个慢变量。
    """

    def __init__(
        self,
        spent: Callable[[], Awaitable[int]],
        *,
        limit_micro_usd: int,
        interval_seconds: float,
        clock: Clock,
    ) -> None:
        self._spent = spent
        self._limit = limit_micro_usd
        self._interval = interval_seconds
        self._clock = clock
        self._checked_at: datetime | None = None
        self._exceeded = False

    @property
    def enabled(self) -> bool:
        return self._limit > 0

    async def allows(self) -> bool:
        if not self.enabled:
            return True
        now = self._clock.now()
        if (
            self._checked_at is not None
            and (now - self._checked_at).total_seconds() < self._interval
        ):
            return not self._exceeded
        self._checked_at = now
        try:
            used = await self._spent()
        except Exception as exc:  # 查不到成本不该让回复停摆
            structlog.get_logger(__name__).warning("budget.check_failed", error=str(exc))
            self._exceeded = False
            return True
        self._exceeded = used >= self._limit
        if self._exceeded:
            structlog.get_logger(__name__).warning(
                "budget.monthly_exceeded", used_micro_usd=used, limit_micro_usd=self._limit
            )
        return not self._exceeded


@dataclass(frozen=True, kw_only=True)
class AutoReplyTick:
    """一次扫描的结果，供日志与测试断言。"""

    scanned: int = 0
    message_id: str | None = None
    replied: bool = False
    reason_code: str | None = None
    error: str | None = None


# ---------------------------------------------------------------- 信号提取


def _text_of(content: Mapping[str, Any]) -> str | None:
    """把 ``text`` 段落拼回正文。

    只取 text 段：``quote`` 段是被引用的**别人的话**，混进正文会让模型
    把引用内容当成本次提问；``system`` 段（拍一拍等）同理。
    """
    parts = content.get("parts")
    if not isinstance(parts, list):
        return None
    texts = [
        part["text"]
        for part in parts
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
    ]
    joined = "\n".join(text for text in texts if text.strip()).strip()
    return joined or None


def _mentions(content: Mapping[str, Any], agent_id: str) -> bool:
    """``@`` 是否指向 Agent。

    注意**不**把 ``kind == "all"`` 当成 @ 我：群里 @所有人 很频繁，
    那样会让 Agent 对每条公告都跳出来。
    """
    mentions = content.get("mentions")
    if not isinstance(mentions, list):
        return False
    return any(
        isinstance(item, dict) and item.get("channel_user_id") == agent_id for item in mentions
    )


def _quotes_agent(content: Mapping[str, Any], agent_id: str) -> bool:
    """本条消息是否引用了 Agent 说过的话。

    微信桌面通道的 refermsg 只给被引用者，因此拿 ``quoted_sender_id``
    比对；``quoted_message_id`` 通常缺失，不能依赖它。
    """
    parts = content.get("parts")
    if not isinstance(parts, list):
        return False
    return any(
        isinstance(part, dict)
        and part.get("type") == "quote"
        and part.get("quoted_sender_id") == agent_id
        for part in parts
    )


def _is_directed(item: PendingMessage, agent_id: str) -> bool:
    """对方是不是在直接对 Agent 说话。

    与 ``ParticipationSignal.is_directed`` 同一套判据，但这里要在**构造
    signal 之前**就知道答案（配额要按被动/主动分账）。两个地方共用同一组
    输入（私聊 / 被 @ / 引用），所以不会出现"决策认为是主动、配额认为是被动"。
    """
    return (
        item.conversation_kind is ConversationKind.DIRECT
        or _mentions(item.content, agent_id)
        or _quotes_agent(item.content, agent_id)
    )


def render_history(
    messages: Sequence[HistoryMessage],
    *,
    agent_id: str,
    conjunction_members: bool = False,
) -> str:
    """把历史消息渲染成 Prompt 的「最近对话」段。

    为什么要标 ``我`` / ``对方``：模型必须能区分"这话是谁说的"。只给一串
    裸文本时，它会把 Agent 自己上一轮的答案当成用户的提问再答一遍。

    ``conjunction_members=True`` 用于**群聊**：那里不止一个"对方"，全员都标
    ``对方`` 会让模型把不同人的事当成同一个人的。按首次出现顺序编号成
    ``成员1`` / ``成员2``……编号只在本次 Prompt 内保持一致即可——模型不需要
    跨轮稳定，只需要在本轮不混人。

    非文本消息（图片/语音/文件）渲染成占位符而不是丢弃：丢弃会让模型以为
    中间那段对话不存在，接话时逻辑断裂。

    **为什么不用真实昵称**：群昵称要从群成员表读，而"遍历群成员"是反风控
    清单上的敏感操作。编号已经足够让模型分清"谁在说"，真实姓名换来的只是
    称呼上的亲切感，不值得为它多一个高危操作。
    """
    labels: dict[str, str] = {}
    lines: list[str] = []
    for item in messages:
        speaker = _speaker_for(item.sender_channel_user_id, agent_id, labels, conjunction_members)
        lines.append(f"{speaker}: {_render_parts(item.content)}")
    return "\n".join(lines)


def addressed_label(
    messages: Sequence[HistoryMessage],
    *,
    agent_id: str,
    sender_id: str,
    conjunction_members: bool,
) -> str:
    """当前这条消息的发言人在历史里的称呼（``成员2`` / ``对方`` / ``你自己``）。

    这是 W3「对谁说」的核心：历史里标了 ``成员1/成员2``，却不告诉模型
    **现在是谁在说话**，它就只能笼统回应全场。实测群里三人对话时，模型会
    把上一个人的观点当成当前提问的前提。

    编号必须与 :func:`render_history` 用同一套规则、同一次遍历顺序，
    否则会出现"历史里是成员2、提问里是成员1"的错位——那比不标更糟。
    """
    labels: dict[str, str] = {}
    for item in messages:
        _speaker_for(item.sender_channel_user_id, agent_id, labels, conjunction_members)
    return _speaker_for(sender_id, agent_id, labels, conjunction_members)


def _speaker_for(
    sender_id: str,
    agent_id: str,
    labels: dict[str, str],
    conjunction_members: bool,
) -> str:
    if sender_id == agent_id:
        return "我"
    if not conjunction_members:
        return "对方"
    return labels.setdefault(sender_id, f"成员{len(labels) + 1}")


def render_recalled(messages: Sequence[RecalledMessage], *, agent_id: str) -> str:
    """把召回结果渲染成 Prompt 的一段。

    **按相关性降序，同时逐条标出时间。** 这两件事必须同时做：

    * 只按时间排会把 rerank 的第一名排到最后，等于把检索做的功扔掉；
    * 只给相关性不给时间，模型分不清"三天前"和"三分钟前"，会把旧状态
      当成现在的（实测：它会把一周前的城市当成现居地）。

    不带消息 id——它对模型没用，只会诱导模型把 id 写进回复。

    放在 application 而不是 infrastructure：这是纯渲染，与 pgvector 无关；
    放反了会让应用层依赖基础设施。
    """
    if not messages:
        return ""
    ordered = sorted(messages, key=lambda item: item.score, reverse=True)
    lines = ["（以下是更早的对话里与这次相关的内容，供参考，不要照搬原话）"]
    for item in ordered:
        speaker = "我" if item.sender_channel_user_id == agent_id else "对方"
        stamp = item.occurred_at.strftime("%m-%d %H:%M")
        lines.append(f"{stamp} {speaker}: {item.text}")
    return "\n".join(lines)


#: 非文本段的占位。与通道侧的 `_PLACEHOLDERS` 保持一致的语义，但不共用常量——
#: 平台不认识具体渠道，这里只是"没有文字内容"的中性表达。
_PART_PLACEHOLDERS: dict[str, str] = {
    "image": "[图片]",
    "audio": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
    "location": "[位置]",
    "card": "[卡片]",
    "quote": "[引用]",
    "system": "[系统消息]",
}


def _render_parts(content: Mapping[str, Any]) -> str:
    """一条消息的全部内容段拼成一行。"""
    parts = content.get("parts")
    if not isinstance(parts, list) or not parts:
        return "[无内容]"
    rendered: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        kind = str(part.get("type") or "")
        if kind == "text":
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                rendered.append(text.strip())
        elif kind == "quote":
            quoted = part.get("quoted_text")
            if isinstance(quoted, str) and quoted.strip():
                rendered.append(f"（引用）{quoted.strip()}")
        else:
            rendered.append(_PART_PLACEHOLDERS.get(kind, f"[{kind or '未知'}]"))
    return " ".join(rendered) or "[无内容]"


def to_produce_command(
    pending: PendingMessage,
    *,
    config: AutoReplyConfig,
    history: str = "",
    memory: str = "",
    recalled: str = "",
    forced_reply: str = "",
    evidence: tuple[EvidenceItem, ...] = (),
    quota: SendQuotaDecision | None = None,
    addressed_to: str = "",
    interest_score: float = 0.0,
) -> ProduceResponseCommand:
    """一条未决策的入站消息 → 一次回复请求。

    渠道侧已经完成格式转换（``mentions`` 里带 Agent 的 channel_user_id、
    ``quote`` 段带被引用者），这里**只读契约字段**，不读 ``ext``：
    契约明确写了 ext 仅供排障，核心逻辑不得依赖它。

    ``history`` 由 ``AutoReplyWorker`` 从 ``messages`` 表装配。为空时行为与
    以前一致（只有本条消息），因此这条改动是向后兼容的。
    """
    agent_id = config.agent_channel_user_id
    is_direct = pending.conversation_kind is ConversationKind.DIRECT
    return ProduceResponseCommand(
        tenant_id=pending.tenant_id,
        workspace_id=pending.workspace_id,
        conversation_id=pending.conversation_id,
        channel_type=pending.channel_type,
        channel_instance_id=pending.channel_instance_id,
        message=IncomingMessage(
            message_id=pending.message_id,
            sender_channel_user_id=pending.sender_channel_user_id,
            occurred_at=pending.occurred_at,
        ),
        signal=ParticipationSignal(
            message_id=pending.message_id,
            occurred_at=pending.occurred_at,
            text=_text_of(pending.content),
            is_direct_message=is_direct,
            mentioned=_mentions(pending.content, agent_id),
            replies_to_agent=_quotes_agent(pending.content, agent_id),
            interest_score=interest_score,
        ),
        stable=StableBlocks(
            rules=config.rules_for(pending.conversation_kind),
            persona=config.persona,
        ),
        recent_messages=history,
        recalled_messages=recalled,
        forced_reply=forced_reply,
        evidence=evidence,
        max_chars=config.max_chars_for(pending.conversation_kind),
        quota=quota,
        addressed_to=addressed_to,
        # 「关于这个人的已知信息」。为空时行为与以前一致（纯本轮对话）。
        memory=memory,
    )


# ------------------------------------------------------------------- worker


class AutoReplyWorker:
    """轮询未决策消息并逐条走 ``ProduceResponseHandler``。

    **一条消息失败不标记为已处理**：``ProduceResponseHandler`` 只在真正
    完成决策后才写 ``chat_actions``，抛错时整笔事务回滚，消息会在下一轮
    重试。重试不会无限持续——超过 ``lookback_seconds`` 的消息自然不再被扫到，
    这也顺带避免"三天前的消息今天突然被回"。
    """

    def __init__(
        self,
        *,
        source: PendingMessageQuery,
        history: ConversationHistoryQuery,
        produce: ProduceResponseHandler,
        clock: Clock,
        config: AutoReplyConfig,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        memory: ConversationMemory | None = None,
        recall: EpisodicRecall | None = None,
        forget_gate: MemoryForgetGate | None = None,
        budget: MonthlyBudgetExceeded | None = None,
        send_ledger: SendLedgerQuery | None = None,
        interest_profile: InterestProfile | None = None,
        interest_scorer: InterestScorer | None = None,
    ) -> None:
        self._source = source
        self._history = history
        self._produce = produce
        self._clock = clock
        self._config = config
        self._sleep: Callable[[float], Awaitable[None]] = sleep or asyncio.sleep
        self._memory = memory
        self._recall = recall
        self._forget_gate = forget_gate
        self._budget = budget
        self._send_ledger = send_ledger
        self._quota = SendQuotaPolicy(config.quota)
        self._interest_profile = interest_profile
        self._interest_scorer = interest_scorer
        # 非加密随机是刻意的：拟人延迟需要"可复现的不均匀"，密码学安全的
        # 随机数分布过于均匀，反而不像人。S311 在此不适用。
        self._random = random.Random(config.random_seed)  # noqa: S311

    async def run_once(self) -> AutoReplyTick:
        now = self._clock.now()
        # 预算闸在扫描之前：这个月已经超了就别再花钱生成。
        # 消息保持 pending 不写 chat_actions——等下个月自动恢复，
        # 而超期的消息本来就会被 lookback 自然淘汰。
        if self._budget is not None and not await self._budget.allows():
            return AutoReplyTick(error="budget_exhausted")
        pending = await self._source.find_pending(
            since=now - timedelta(seconds=self._config.lookback_seconds),
            exclude_sender=self._config.agent_channel_user_id,
            limit=self._config.batch_limit,
        )
        if not pending:
            return AutoReplyTick()

        # 一次只处理最早的一条：并发决定会让多条回复同时涌向通道，
        # 那正是风控最敏感的模式。
        item = pending[0]

        # 拟人延迟必须在**决定之前**：真人看到消息先读完再想，不是立刻回复。
        # 这条延迟比打字延迟更能消除机器指纹——因为它打散的是"回应时机"，
        # 而机器在这个维度上是稳定的 2~3 秒。
        await self._think_delay()

        # 遗忘门在生成之前：它是系统动作，不该等模型决定要不要回，也不该
        # 白花一次生成调用。命中的消息用确定性模板回复，跳过 LLM。
        intercept = await self._intercept_forget(item)
        if intercept is not None:
            forced = to_produce_command(item, config=self._config, forced_reply=intercept.reply)
            forced_result = await self._produce.handle(forced)
            if isinstance(forced_result, Err):
                error = forced_result.error
                if error.retryable:
                    return AutoReplyTick(
                        scanned=len(pending), message_id=item.message_id, error=error.code
                    )
                await self._produce.abandon(forced, reason_code=f"forget_failed:{error.code}")
                return AutoReplyTick(
                    scanned=len(pending),
                    message_id=item.message_id,
                    replied=False,
                    reason_code=f"forget_failed:{error.code}",
                )
            return AutoReplyTick(
                scanned=len(pending),
                message_id=item.message_id,
                replied=forced_result.value.sendable,
                reason_code=intercept.action,
            )

        history, history_messages = await self._load_history(item)
        history_ids = tuple(message.message_id for message in history_messages)
        memory = await self._describe_memory(item)
        recalled, recalled_hits = await self._recall_messages(item, history_ids=history_ids)
        evidence = await self._evidence_pool(
            item, history_messages=history_messages, recalled_hits=recalled_hits
        )
        quota = await self._quota_decision(item, now)
        interest = await self._interest_decision(item)
        # 群聊才标「谁在问」：私聊只有两个人，标了反而啰嗦
        conjunction = item.conversation_kind is not ConversationKind.DIRECT
        addressed = addressed_label(
            history_messages,
            agent_id=self._config.agent_channel_user_id,
            sender_id=item.sender_channel_user_id,
            conjunction_members=conjunction,
        )
        command = to_produce_command(
            item,
            config=self._config,
            history=history,
            memory=memory,
            recalled=recalled,
            evidence=evidence,
            quota=quota,
            addressed_to="" if item.conversation_kind is ConversationKind.DIRECT else addressed,
            interest_score=interest,
        )
        result = await self._produce.handle(command)
        if isinstance(result, Err):
            error = result.error
            if error.retryable:
                # 上游抖动：保持 pending，下一轮再试。静默吞消息比多花几次调用糟。
                return AutoReplyTick(
                    scanned=len(pending),
                    message_id=item.message_id,
                    error=error.code,
                )
            # 不可重试（如模型输出不合协议）：标记为已决策，切断重试风暴。
            await self._produce.abandon(command, reason_code=f"generation_failed:{error.code}")
            return AutoReplyTick(
                scanned=len(pending),
                message_id=item.message_id,
                replied=False,
                reason_code=f"generation_failed:{error.code}",
            )

        # 抽取与索引放在回复落库**之后**，且不改变本次返回结果：
        # 记忆是增强项，失败不该影响"这条消息已经处理过"这个事实。
        await self._observe(item, history)
        await self._index(item)

        return AutoReplyTick(
            scanned=len(pending),
            message_id=item.message_id,
            replied=result.value.sendable,
            reason_code=reason_code(result.value.outcome),
        )

    async def _intercept_forget(self, item: PendingMessage):  # type: ignore[no-untyped-def]
        """问遗忘门这条消息是不是「忘掉我的某某」。

        返回 ``None`` 表示与遗忘无关。门**约定不抛异常**，这里仍兜一层：
        门坏了最多是"这句话没被当成遗忘请求"，不该让消息卡在 pending。
        """
        if self._forget_gate is None:
            return None
        text = _text_of(item.content)
        if not text:
            return None
        try:
            return await self._forget_gate.intercept(
                tenant_id=item.tenant_id,
                channel_type=item.channel_type,
                channel_instance_id=item.channel_instance_id,
                channel_user_id=item.sender_channel_user_id,
                text=text,
                at=item.occurred_at,
            )
        except Exception as exc:  # pragma: no cover - Port 约定不抛，兜底
            structlog.get_logger(__name__).warning("auto_reply.forget_gate_failed", error=str(exc))
            return None

    def _recall_senders(self, item: PendingMessage) -> tuple[str, ...] | None:
        """群聊要按发言人收窄召回；私聊不需要。

        私聊里会话就只有两个发言人，"按发言人过滤"和"不滤"等价，多一层条件
        只是白增加一次参数绑定。群里则必须收窄——否则回答 A 时会召回 B 说过的话。
        """
        if item.conversation_kind is ConversationKind.DIRECT:
            return None
        senders = [item.sender_channel_user_id]
        agent = self._config.agent_channel_user_id
        if agent and agent not in senders:
            senders.append(agent)
        return tuple(senders)

    async def _load_history(self, item: PendingMessage) -> tuple[str, tuple[HistoryMessage, ...]]:
        """装配「最近对话」。失败只降级为空历史，不阻断回复。

        历史是增强项：查不到最多是"答得笨一点"，而抛异常会让这条消息
        一直停在 pending 反复重试，比答得笨糟得多。

        同时把消息对象带出去：证据池要用它们的内容，语义召回要排除它们的 id。
        再查一次既多一次往返，也会让两次快照可能不一致。
        """
        if self._config.history_limit <= 0:
            return "", ()
        try:
            messages = await self._history.recent_messages(
                conversation_id=item.conversation_id,
                cursor=HistoryCursor.of(item),
                limit=self._config.history_limit,
            )
        except Exception as exc:
            structlog.get_logger(__name__).warning(
                "auto_reply.history_failed", conversation_id=item.conversation_id, error=str(exc)
            )
            return "", ()
        return (
            render_history(
                messages,
                agent_id=self._config.agent_channel_user_id,
                # 群聊里可能有多个发言人，全员标"对方"会让模型混人。
                conjunction_members=item.conversation_kind is not ConversationKind.DIRECT,
            ),
            tuple(messages),
        )

    async def _recall_messages(
        self, item: PendingMessage, *, history_ids: tuple[str, ...]
    ) -> tuple[str, tuple[RecalledMessage, ...]]:
        """语义召回「更早的相关对话」。失败降级为空。

        查询用当前这条消息的正文。没有正文（图片/语音）时不召回：拿
        "[图片]"去算相似度只会捞回一堆无关内容。
        """
        if self._recall is None or self._config.recall_limit <= 0:
            return "", ()
        query = _text_of(item.content)
        if not query or is_low_information(query):
            return "", ()
        try:
            found = await self._recall.recall(
                tenant_id=item.tenant_id,
                conversation_id=item.conversation_id,
                query=query,
                exclude_message_ids=(*history_ids, item.message_id),
                limit=self._config.recall_limit,
                # 群里只召回「当前发言人 + 我自己」说过的话：别人的话进了
                # 证据池，会把 B 的情况安到 A 头上，还会让核验误判通过。
                senders=self._recall_senders(item),
            )
        except Exception as exc:  # pragma: no cover - Port 约定不抛，兜底
            structlog.get_logger(__name__).warning("auto_reply.recall_failed", error=str(exc))
            return "", ()
        hits = tuple(found)
        return render_recalled(hits, agent_id=self._config.agent_channel_user_id), hits

    async def _evidence_pool(
        self,
        item: PendingMessage,
        *,
        history_messages: tuple[HistoryMessage, ...],
        recalled_hits: tuple[RecalledMessage, ...],
    ) -> tuple[EvidenceItem, ...]:
        """构造本轮证据池：只有**真的喂给过模型**的材料才进池。

        为什么不把整个会话的历史都放进去：池是"模型可以说'我依据这个'"的白名单，
        放进没喂过的材料等于允许它引用看不见的东西——那和没有核验是一回事。

        失败一律返回空池（等于放弃核验），不阻断回复。
        """
        pool: list[EvidenceItem] = []
        seen: set[str] = set()

        for message in history_messages:
            ref = f"msg:{message.message_id}"
            if ref not in seen:
                seen.add(ref)
                pool.append(EvidenceItem(ref=ref, text=_render_parts(message.content)))

        for hit in recalled_hits:
            ref = f"msg:{hit.message_id}"
            if ref not in seen:
                seen.add(ref)
                pool.append(EvidenceItem(ref=ref, text=hit.text))

        if self._memory is not None:
            try:
                facts = await self._memory.evidence(
                    tenant_id=item.tenant_id,
                    channel_type=item.channel_type,
                    channel_instance_id=item.channel_instance_id,
                    channel_user_id=item.sender_channel_user_id,
                    seen_at=item.occurred_at,
                )
            except Exception as exc:  # pragma: no cover - Port 约定不抛
                structlog.get_logger(__name__).warning(
                    "auto_reply.evidence_memory_failed", error=str(exc)
                )
                facts = ()
            for ref, text in facts:
                if ref not in seen:
                    seen.add(ref)
                    pool.append(EvidenceItem(ref=ref, text=text))

        return tuple(pool)

    async def _index(self, item: PendingMessage) -> None:
        """把这条消息写进向量索引，供以后召回。

        放在决策之后：索引是"为了将来"，不该拖慢或阻断这一次回复。
        """
        if self._recall is None:
            return
        try:
            await self._recall.index(
                tenant_id=item.tenant_id,
                conversation_id=item.conversation_id,
                messages=(
                    HistoryMessage(
                        message_id=item.message_id,
                        sender_channel_user_id=item.sender_channel_user_id,
                        occurred_at=item.occurred_at,
                        content=item.content,
                    ),
                ),
            )
        except Exception as exc:  # pragma: no cover - Port 约定不抛，兜底
            structlog.get_logger(__name__).warning("auto_reply.index_failed", error=str(exc))

    async def _describe_memory(self, item: PendingMessage) -> str:
        """取「关于这个人的已知信息」。失败降级为空串。"""
        if self._memory is None:
            return ""
        try:
            return await self._memory.describe(
                tenant_id=item.tenant_id,
                channel_type=item.channel_type,
                channel_instance_id=item.channel_instance_id,
                channel_user_id=item.sender_channel_user_id,
                seen_at=item.occurred_at,
            )
        except Exception as exc:  # pragma: no cover - Port 约定不抛，兜底
            structlog.get_logger(__name__).warning(
                "auto_reply.memory_describe_failed", error=str(exc)
            )
            return ""

    async def _quota_decision(
        self, item: PendingMessage, now: datetime
    ) -> SendQuotaDecision | None:
        """查最近 24 小时的发送流水，判定现在还能不能再发。

        ``send_ledger`` 未注入时返回 ``None``（不检查）——这条路径是给
        既有单测和调试入口用的，它们构造 worker 时不会提供仓储。

        查询失败也返回 ``None`` 而不是拦下：配额是"防止说太多"的护栏，
        不是"防止漏回"的关卡。读不到流水就当成没配，让消息照常处理——
        静默丢消息比多发一条更糟。
        """
        if self._send_ledger is None:
            return None
        try:
            records = await self._send_ledger.recent_sends(
                conversation_id=item.conversation_id, since=now - timedelta(hours=24)
            )
        except Exception as exc:  # pragma: no cover - 仓储异常兜底
            structlog.get_logger(__name__).warning("auto_reply.send_ledger_failed", error=str(exc))
            return None

        # 主动/被动由"对方有没有直接找我"决定，而不是由调用方猜：
        # 私聊与 @ 都是对方挑起的，其余都是 Agent 自己想插话。
        directed = _is_directed(item, self._config.agent_channel_user_id)
        kind = SendKind.PASSIVE if directed else SendKind.PROACTIVE
        scope = (
            SendScope.DIRECT
            if item.conversation_kind is ConversationKind.DIRECT
            else SendScope.GROUP
        )
        return self._quota.decide(records, kind=kind, scope=scope, now=now)

    async def _interest_decision(self, item: PendingMessage) -> float:
        """这条消息与「发言人自己的兴趣」的匹配度（W4）。

        **只在群聊里算**：私聊的参与决策本来就走 directed 分支，兴趣分用不上，
        白花一次嵌入。**未被直接点名时才算**同理——被 @ 了就该回，没有必要
        先证明"这事我关心"。

        任何一步缺失（没配画像、没配打分器、画像为空、嵌入失败）都返回 0.0，
        即"不主动说话"。这不是保守，是唯一正确的默认：没有依据就不该插嘴。
        """
        if self._interest_profile is None or self._interest_scorer is None:
            return 0.0
        if _is_directed(item, self._config.agent_channel_user_id):
            return 0.0
        text = _text_of(item.content)
        if not text:
            return 0.0
        try:
            terms = await self._interest_profile.interest_terms(
                tenant_id=item.tenant_id,
                channel_type=item.channel_type,
                channel_instance_id=item.channel_instance_id,
                channel_user_id=item.sender_channel_user_id,
                seen_at=item.occurred_at,
            )
            if len(terms) < self._config.interest_min_terms:
                # 画像太薄：用一个标签代表一个人，判断必然偏。明确短路。
                return 0.0
            return await self._interest_scorer.score(text=text, terms=terms)
        except Exception as exc:  # pragma: no cover - Port 约定不抛，兜底
            structlog.get_logger(__name__).warning("auto_reply.interest_failed", error=str(exc))
            return 0.0

    async def _observe(self, item: PendingMessage, history: str) -> None:
        """抽取本条消息里的事实。

        低信息量的消息（"嗯""好的""哈哈"）不送抽取：既浪费一次模型调用，
        也不可能含稳定事实。这个预筛是"每条都抽"与"贵到不敢抽"之间的折中。
        """
        if self._memory is None:
            return
        text = _text_of(item.content)
        if not text or is_low_information(text):
            return
        try:
            await self._memory.observe(
                tenant_id=item.tenant_id,
                workspace_id=item.workspace_id,
                channel_type=item.channel_type,
                channel_instance_id=item.channel_instance_id,
                channel_user_id=item.sender_channel_user_id,
                conversation_id=item.conversation_id,
                text=text,
                history=history,
                occurred_at=item.occurred_at,
            )
        except Exception as exc:  # pragma: no cover - Port 约定不抛，兜底
            structlog.get_logger(__name__).warning(
                "auto_reply.memory_observe_failed", error=str(exc)
            )

    async def _think_delay(self) -> None:
        low, high = self._config.think_delay_seconds
        if high <= 0:
            return
        seconds = self._random.uniform(low, high)
        if seconds > 0:
            await self._sleep(seconds)

    async def run_forever(
        self,
        *,
        interval_seconds: float,
        stop: asyncio.Event | None = None,
    ) -> None:
        log = structlog.get_logger(__name__)
        while stop is None or not stop.is_set():
            try:
                tick = await self.run_once()
            except Exception:
                log.exception("auto_reply.tick_failed")
            else:
                if tick.error:
                    log.warning(
                        "auto_reply.produce_failed",
                        message_id=tick.message_id,
                        error=tick.error,
                    )
                elif tick.message_id is not None:
                    log.info(
                        "auto_reply.decided",
                        message_id=tick.message_id,
                        replied=tick.replied,
                        reason_code=tick.reason_code,
                    )
            await _wait_or_stop(interval_seconds, stop)
        log.info("auto_reply.stopped")


async def _wait_or_stop(seconds: float, stop: asyncio.Event | None) -> None:
    """等待，但可被 ``stop`` 提前唤醒，避免关停时要等满一个轮询周期。"""
    if stop is None:
        await asyncio.sleep(seconds)
        return
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)
