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
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Protocol

import structlog

from nexus.modules.access.api import (
    AccessAdminGate,
    AccessPolicyNotReadyError,
    AccessStoreUnavailableError,
    AdminMessageContext,
)
from nexus.modules.conversation.application.content import (
    VOICE_REQUEST_QUIET_SECONDS,
    is_short_voice_request,
    message_voice_modality,
    text_of,
)
from nexus.modules.conversation.application.encounters import (
    EncounterTracker,
    render_roster,
)
from nexus.modules.conversation.application.episode_memory import (
    EpisodeMemoryManager,
    EpisodeRecall,
)
from nexus.modules.conversation.application.images import image_failure, image_refs, load_images
from nexus.modules.conversation.application.knowledge import KnowledgeService
from nexus.modules.conversation.application.memory_tools import ToolContext
from nexus.modules.conversation.application.mind import ReflectionRunner
from nexus.modules.conversation.application.nudge import NUDGE_MAX_AGE, NudgeResponder, NudgeVerdict
from nexus.modules.conversation.application.nudge_expression import NudgeExpressionGenerator
from nexus.modules.conversation.application.person_directory import (
    LocalPersonDirectory,
    PersonDirectory,
)
from nexus.modules.conversation.application.personal_memory import (
    PersonalMemory,
    PersonalMemoryReply,
)
from nexus.modules.conversation.application.ports import (
    ChannelDisplayNames,
    CommitmentMemoryManager,
    ConversationHistoryQuery,
    ConversationMemory,
    EpisodicRecall,
    EvidenceItem,
    HistoryCursor,
    HistoryMessage,
    MemoryForgetGate,
    MemoryLearningPolicyStore,
    MemorySourceCorrector,
    NamedPeopleQuery,
    PendingMessage,
    PendingMessageQuery,
    PersonAliasStore,
    RecalledMessage,
    ReplyTurn,
    SendLedgerQuery,
)
from nexus.modules.conversation.application.preference import (
    PreferenceService,
    PreferenceSnapshot,
)
from nexus.modules.conversation.application.produce_response import (
    TURN_COVERED_REASON,
    ProduceResponseCommand,
    ProduceResponseResult,
    reason_code,
)
from nexus.modules.conversation.application.prompt import (
    DEFAULT_PERSONA,
    DIRECT_RULES,
    GROUP_RULES,
    TOOL_CONTRACT,
    StableBlocks,
)
from nexus.modules.conversation.application.recall_scope import RecallScope, scope_for
from nexus.modules.conversation.application.role_relationships import (
    PRIVATE_WITHDRAW,
    RoleConsentWriter,
    consent_binding_id,
    is_role_consent,
)
from nexus.modules.conversation.domain.alias import (
    equivalent_pairs,
    introduced_aliases,
    self_aliases,
)
from nexus.modules.conversation.domain.correction import (
    is_explicit_self_correction,
    normalize_correction_quote,
)
from nexus.modules.conversation.domain.hanging import detect, follow_up_instruction
from nexus.modules.conversation.domain.knowledge import detect_teaching
from nexus.modules.conversation.domain.memory_control import MemoryControl, memory_control
from nexus.modules.conversation.domain.participation import (
    CONTINUATION_MAX_TURNS,
    CONTINUATION_WINDOW,
    ParticipationSignal,
    TurnContext,
    group_control,
    is_continuation,
    is_low_information,
)
from nexus.modules.conversation.domain.send_quota import (
    SendKind,
    SendQuotaConfig,
    SendQuotaDecision,
    SendQuotaPolicy,
    SendScope,
)
from nexus.modules.conversation.domain.social import SocialScope
from nexus.modules.conversation.domain.turn_plan import TurnCandidate, plan_turn
from nexus.modules.conversation.domain.value_objects import ConversationKind, IncomingMessage
from nexus.modules.knowledge.api import FactAudience
from nexus.shared.application.clock import Clock
from nexus.shared.application.content import semantic_text
from nexus.shared.application.embedding import EmbeddingCallError
from nexus.shared.application.llm import LlmImage
from nexus.shared.application.media import ImageStore
from nexus.shared.application.result import Err, Result
from nexus.shared.application.tracing import Tracer, observe_span
from nexus.shared.domain.errors import DomainError, InvalidValueError


@dataclass(frozen=True, kw_only=True)
class AutoReplyConfig:
    """桥接策略。

    ``agent_channel_user_id`` 是硬需求而非可选优化：没有它就分不清
    "别人发的"和"我自己发的"，Agent 会把刚说出去的话当新消息再回一遍。
    组合根在它为空的条件下不会构建 worker。
    """

    agent_channel_user_id: str
    agent_display_name: str = ""
    vision_enabled: bool = False
    contextual_nudge_enabled: bool = False
    conversation_segments_enabled: bool = False
    memory_corrections_enabled: bool = False
    memory_tools_enabled: bool = False
    """是否开放记忆查询工具（G1）。**默认关**——关掉时行为与引入前逐字一致。"""
    group_controls_enabled: bool = False
    mention_enabled: bool = False
    """是否允许她在群里**真 @ 到人**（微信里带 ``atuserlist`` 的真提及）。

    默认关：这条路径要动发送侧（输入 ``@`` → 成员弹层 → 选中 → 正文），
    比纯粘贴风险高一个量级，必须先真机单条验证过再开。关着时提示词会明确
    禁止她声称自己 @ 了谁——"先答应、再做不到"是真机实测过的坑。
    """
    vision_max_images: int = 3
    lookback_seconds: int = 300
    batch_limit: int = 1
    persona: str = DEFAULT_PERSONA
    follow_up_enabled: bool = False
    """是否允许她主动接起悬着的话头（P5）。**默认关**，见 ``_follow_up_once``。"""
    follow_up_open_loop: bool = True
    """是否允许她回头提自己说过的"下次聊"。只在私聊生效。"""
    interest_alive_window: timedelta = timedelta(minutes=30)
    """群聊判"还热着"的时间窗。"""
    interest_alive_min_messages: int = 2
    """窗内至少几条别人发的消息才算"有人在聊"（含当前这条）。"""
    follow_up_lookback: timedelta = timedelta(days=3)
    """往回想多久。超过三天的问句现在接一句只会让人莫名其妙。"""
    follow_up_limit: int = 10
    """一轮最多检查几个会话。主动开口要慢，不要一次扫一遍通讯录。"""
    interest_open: bool = False
    """群里「没人点她也可能开口」。默认关：阈值未灰度前放开等于让她乱插嘴。

    它只影响**参与决策**。偏好命中注入不受它控制——被 @ 时同样要知道
    这句话踩没踩她的雷。"""
    preferences: str = ""
    """种子偏好的静态描述（进稳定前缀）。长出来的偏好**不能**放这里——
    它会随互动变化，放进前缀等于每轮都破缓存。"""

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
    proactive_max_chars: int = 40
    """**主动插话**的字数上限，比群聊被动回复更短。

    真人水群就是一两句（"我也想吃！牛油锅还是清汤？" 14 字）。而字数不只
    影响观感，还直接影响**打字时长**：4 字/秒下 40 字约 20 秒，180 字要 60 秒
    以上——"这个人打字怎么这么久"本身就是机器指纹。
    """
    interest_shadow: bool = True
    """影子模式：命中只记账、**不发送**。

    **默认 ``True`` 是刻意选的失败方向**：如果你打开了 ``interest_open``
    却忘了配这一项，得到的是"她判断了但没说"（可回滚、可审查），
    而不是"她按一套没验证过的标准在群里开口了"（不可撤回）。
    """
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
    """拟人延迟的**区间声明**（真正执行 sleep 的是 ``ReplyPipeline``）。

    这不是仪式感，是风控。实测真人回复延迟在 5~30 秒之间且**每次都不同**，
    而机器是稳定的 2~3 秒——"稳定"本身就是最强的指纹。

    **落点在"确定要开口之后"**：延迟的观察者是收到回复的人，"决定不接"
    的路径上没有人能看到它（2026-11-20 事故：把它放在所有判定之前，
    每条不讲话的决策也白占单会话 lane 11.3 秒）。容器从同一份 settings
    读出这个区间，一份喂给流水线执行、一份喂给这里做范围校验。

    ``(0.0, 0.0)`` 关闭（测试用）。
    """

    random_seed: int | None = None
    """固定随机种子供测试断言；生产留 None。"""

    quota: SendQuotaConfig = field(default_factory=SendQuotaConfig)
    """发送配额（W2）。默认值见 ``SendQuotaConfig``。

    配成 0 表示"永不发送"，不是"不限"——安全默认值必须是关。
    """

    """画像里至少要有几条兴趣词条才计算兴趣分（W4）。

    只有一条"喜欢摄影"就决定要不要插话，等于用一个标签代表一个人。
    """

    merge_quiet_seconds: float = 6.0
    """静默窗（W5 消息聚合）：最后一条消息安静这么久，才算"这一批说完了"。

    **按实测节奏定，不是按直觉定。** 2026-10-31 真机测到对方连发三句的间隔是
    3~6 秒，而当时的 1.5 秒窗口只能合并相邻两条——第一版把 1.5 秒当成"够快了"，
    实际是所有参考实现里最小的（OpenClaw 默认 2 秒、WhatsApp 5 秒）。

    代价是单条消息最多多等 ``quiet - 已过时间``，而且**只在"这个人可能还在打字"
    时才等**：批尾之后若全是别人在说话，合并本来也合不进来，立即结束等待
    （2026-11-22 修正；原逻辑等的是"整个会话安静"，忙碌群里 tail 永不安静，
    每个决策都耗到 ``merge_max_wait``，那是那次事故的主因）。
    **宁可多等 1 秒，也不要半合并。**

    ``0`` 关闭聚合（总开关），退回"一条消息一条回复"。
    """

    merge_max_wait_seconds: float = 20.0
    """硬上限：对方一直不停发，到这个时间也必须先回一次。

    没有这个上限，一个连续刷屏的用户能让它永远不开口。语音 agent 的
    endpointing 把它叫 ``max wait``，n8n 的 debounce 节点叫 ``Max Wait Time``。

    必须明显大于 ``merge_quiet_seconds``：否则窗口还没走完就被上限掐断，
    等于静默窗白设。
    """

    merge_max_messages: int = 5
    """单批最多合并几条。超了取**最后** N 条。
    一个人刷 20 句时，人也只回最后几句的要点；更早的记 ``merged_overflow``，
    不静默丢弃（那些行同时是"这条我想过没有"的标记）。
    """

    voice_fast_reply_enabled: bool = False

    reconcile_shadow: bool = True
    """**会话级合并的影子模式**：只记录"如果按水平触发会怎么选"，不改变发送。

    2026-11-20 事故的根因是任务模型本身：每条消息一个任务、按时间升序串行，
    入站一快就无界积压（46 分钟 262 条消息、决策延迟从 13 秒涨到 593 秒）。
    修法是改成"关心会话当前状态"（level-triggered + conflation），但那是
    架构级改动，必须先看清"新规则会选哪条、会作废哪些"再切。

    影子期间每次决策多一次 ``_pending_snapshot()`` 查询（按会话+时间索引的
    ``SELECT``），除一行结构化日志外不产生任何副作用。切真跑前要求：
    硬指向消息的漏回率 = 0，且被 supersede 的消息里没有一条是 @ 她的。
    """

    memory_privacy_controls_enabled: bool = False
    cross_session_memory_enabled: bool = True
    cross_session_days: int = 30
    """「最近认识谁」回看多少天。默认 30：更早的还叫"最近"就不像话了。"""

    cross_session_limit: int = 15
    """熟人册一次最多带几个人。多了会把当前对话挤出上下文。

    2026-11-25 从 8 抬到 15：8 个名额在 26 个联系人时太紧，被问到的人掉出
    名单就会变成"我不认识他"（实测茶云、羊驼都掉在外面）。每行约 60 字，
    15 行仍远小于当前对话本身；再大就该改成"按需查"而不是全量塞。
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
        if self.proactive_max_chars <= 0:
            raise ValueError("proactive_max_chars 必须为正")
        if self.merge_quiet_seconds < 0:
            raise ValueError("merge_quiet_seconds 不能为负")
        if self.merge_max_wait_seconds < 0:
            raise ValueError("merge_max_wait_seconds 不能为负")
        if self.merge_max_messages < 1:
            raise ValueError("merge_max_messages 至少为 1（否则这一批里没有可回复的消息）")

    def rules_for(self, kind: ConversationKind) -> str:
        """按会话类型选人设。私聊与群聊的社交语境完全不同，不能共用一份。"""
        return self.direct_rules if kind is ConversationKind.DIRECT else self.group_rules

    @property
    def tool_contract(self) -> str:
        """告诉模型**它有哪些工具、什么时候必须用**。

        这个字段在 ``StableBlocks`` 里一直存在，但从来没人给它赋值——
        于是工具虽然下发了，模型连"我能查"都不知道。2026-11-24 实测：
        最近 3352 条出站响应里 ``audit.tool_calls`` **全是空数组**，
        一次都没调用过（连带"问某人是谁却答不知道"）。
        """
        if not self.memory_tools_enabled:
            return ""
        return TOOL_CONTRACT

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
    covered: tuple[str, ...] = ()
    """这一轮决策覆盖了哪些消息（W5）。批尾在前，其余按时间顺序。

    没有它就看不出"一次回复吃掉了 3 条消息"——排查"这句为什么没回"时，
    只能看到批尾那条有回复，另外两条像是凭空消失。
    """
    merged: int = 0
    """同批被合并进这一条回复的消息数（不含批尾本身）。"""


@dataclass(frozen=True, kw_only=True)
class _CommitmentFailureIntercept:
    reply: str
    action: str


# ---------------------------------------------------------------- 信号提取


def _text_of(content: Mapping[str, Any]) -> str | None:
    """把 ``text`` 段落拼回正文。

    规则在 :func:`nexus.modules.conversation.application.content.text_of`：
    接收侧（落库即学称呼）与生成侧（装配 Prompt）必须用同一份，
    否则"决策看到的"和"记住的"会不是同一句话。
    """
    return text_of(content)


#: 通道读不到被引用内容时写下的占位。它们对模型没有信息量，还会诱导它
#: 把"[引用了一个表情]"当成真的引用内容去讨论。
_QUOTE_PLACEHOLDERS = (
    "[引用了一个",
    "[非文本]",
    "[图片]",
    "[语音]",
    "[表情]",
    "[视频]",
    "[文件]",
    "[链接]",
)


def _quoted_texts(content: Mapping[str, Any]) -> tuple[str, ...]:
    """这条消息**引用**了哪些文字（按出现顺序，已过滤占位）。

    被引用的图片/语音不在这里：通道侧已经把那张图作为 image part 塞回来、
    把语音转写作为 text part 追加了，所以它们本来就进得了模型的眼睛。
    这里补的是通道唯一没法"附加"的东西——**被引用的纯文本**。
    """
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ()
    found: list[str] = []
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "quote":
            continue
        text = part.get("quoted_text")
        if not isinstance(text, str):
            continue
        cleaned = text.strip()
        if not cleaned or cleaned.startswith(_QUOTE_PLACEHOLDERS):
            continue
        found.append(cleaned)
    return tuple(found)


def _quote_context(items: Sequence[PendingMessage]) -> str:
    """把这一轮（可能是整批）引用到的文字拼成一段，供 Prompt 使用。"""
    blocks: list[str] = []
    for item in items:
        blocks.extend(_quoted_texts(item.content))
    if not blocks:
        return ""
    return "\n".join(f"- {block}" for block in dict.fromkeys(blocks))


def _quoted_correction_source(
    item: PendingMessage, history_messages: Sequence[HistoryMessage]
) -> HistoryMessage | None:
    if not is_explicit_self_correction(_text_of(item.content)):
        return None
    parts = item.content.get("parts")
    if not isinstance(parts, list):
        return None
    quotes = [part for part in parts if isinstance(part, dict) and part.get("type") == "quote"]
    if len(quotes) != 1 or quotes[0].get("quoted_sender_id") != item.sender_channel_user_id:
        return None
    quote = quotes[0]
    quoted_message_id = quote.get("quoted_message_id")
    quoted_text = quote.get("quoted_text")
    if not isinstance(quoted_message_id, str) and not isinstance(quoted_text, str):
        return None
    matches = [
        message
        for message in history_messages
        if message.sender_channel_user_id == item.sender_channel_user_id
        and (
            message.message_id == quoted_message_id
            if isinstance(quoted_message_id, str)
            else isinstance(quoted_text, str)
            and normalize_correction_quote(semantic_text(_text_of(message.content) or ""))
            == normalize_correction_quote(semantic_text(quoted_text))
        )
    ]
    if len(matches) != 1:
        return None
    if isinstance(quoted_text, str) and normalize_correction_quote(
        semantic_text(_text_of(matches[0].content) or "")
    ) != normalize_correction_quote(semantic_text(quoted_text)):
        return None
    return matches[0]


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


def _mention_ids(content: Mapping[str, Any], agent_id: str) -> tuple[str, ...]:
    """本条消息 ``@`` 到的人（排除 Agent 自己）。

    只用来给别名绑定找目标："这位就是松洋师傅"里的"这位"到底是谁，
    只有 ``@`` 能确定地回答。没有 ``@`` 就不绑。
    """
    mentions = content.get("mentions")
    if not isinstance(mentions, list):
        return ()
    found: list[str] = []
    for item in mentions:
        if not isinstance(item, dict):
            continue
        channel_user_id = item.get("channel_user_id")
        if not isinstance(channel_user_id, str) or not channel_user_id:
            continue
        if channel_user_id == agent_id or channel_user_id in found:
            continue
        found.append(channel_user_id)
    return tuple(found)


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


def _mentions_other(content: Mapping[str, Any], agent_id: str) -> bool:
    """这条消息 @ 了别人（有 @ 但都不是她）。

    **只用来给"对话延续"踩刹车**：她跟 A 聊着，A 转头 @ 了 B，
    她就不该接——那是抢话。原来的文案里写了这条规则，但代码里没实现。
    """
    mentions = content.get("mentions")
    if not isinstance(mentions, list) or not mentions:
        return False
    return not _mentions(content, agent_id)


def _quotes_other(content: Mapping[str, Any], agent_id: str, sender_id: str = "") -> bool:
    """这条消息引用的是**第三方**的话（既不是她，也不是发送者自己）。

    引用 ≠ 在对谁说话。2026-11-09 真机：群里用户引用**自己**刚发的表情问
    「这个图好玩吗」，旧判据只看"引用的不是她"，于是判成"他在跟别人说话"
    → `addressed_to_other` → **带引用的消息全被无视**（`:927`/`:929`）。
    正确的边界是"引用了一个第三人的话"，那才是插话的刹车。
    """
    parts = content.get("parts")
    if not isinstance(parts, list):
        return False
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "quote":
            continue
        quoted = str(part.get("quoted_sender_id") or "")
        if quoted and quoted not in {agent_id, sender_id}:
            return True
    return False


def _is_nudge(item: PendingMessage) -> bool:
    """这条消息是不是"拍一拍"。

    判据是 ``system`` 段的 ``event``，**不看文本**：「有人拍了拍你」这种措辞
    会随版本变，事件码是契约的一部分。至于"拍的是不是她"，由 ``mentions``
    表达——所以调用方要同时看 ``_is_nudge`` 与发送者。

    第一版拍一拍完全装死：文本是「有人拍了拍你」，被当成低信息量系统消息整条
    丢掉，而这一行连 sender 都是 ``unknown``。
    """
    parts = item.content.get("parts")
    if not isinstance(parts, list):
        return False
    return any(
        isinstance(part, dict)
        and part.get("type") == "system"
        and part.get("event") == "message.patted"
        for part in parts
    )


def render_history(
    messages: Sequence[HistoryMessage],
    *,
    agent_id: str,
    conjunction_members: bool = False,
    names: Mapping[str, str] | None = None,
) -> str:
    """把历史消息渲染成 Prompt 的「最近对话」段。

    为什么要标 ``我`` / ``对方``：模型必须能区分"这话是谁说的"。只给一串
    裸文本时，它会把 Agent 自己上一轮的答案当成用户的提问再答一遍。

    ``conjunction_members=True`` 用于**群聊**：那里不止一个"对方"，全员都标
    ``对方`` 会让模型把不同人的事当成同一个人的。按首次出现顺序编号成
    ``成员1`` / ``成员2``……编号只在本次 Prompt 内保持一致即可——模型不需要
    跨轮稳定，只需要在本轮不混人。

    ``names`` 是 ``channel_user_id → 显示名``（昵称/备注）。有名字就用名字，
    没有才退回 ``成员N``；**同名两人**时写成 ``名字(成员N)``，靠编号区分。
    这一路以前是没有的：通道从来没上报过昵称，于是整段历史只有编号，
    介绍过的人隔天就认不出来。

    非文本消息（图片/语音/文件）渲染成占位符而不是丢弃：丢弃会让模型以为
    中间那段对话不存在，接话时逻辑断裂。
    """
    labels = speaker_labels(
        messages,
        agent_id=agent_id,
        conjunction_members=conjunction_members,
        names=names,
    )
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
    names: Mapping[str, str] | None = None,
) -> str:
    """当前这条消息的发言人在历史里的称呼（``成员2`` / ``对方`` / ``你自己``）。

    这是 W3「对谁说」的核心：历史里标了 ``成员1/成员2``，却不告诉模型
    **现在是谁在说话**，它就只能笼统回应全场。实测群里三人对话时，模型会
    把上一个人的观点当成当前提问的前提。

    编号必须与 :func:`render_history` 用同一套规则、同一次遍历顺序，
    否则会出现"历史里是成员2、提问里是成员1"的错位——那比不标更糟。
    """
    labels = speaker_labels(
        messages,
        agent_id=agent_id,
        conjunction_members=conjunction_members,
        names=names,
    )
    return _speaker_for(sender_id, agent_id, labels, conjunction_members, names)


def _speaker_for(
    sender_id: str,
    agent_id: str,
    labels: dict[str, str],
    conjunction_members: bool,
    names: Mapping[str, str] | None = None,
) -> str:
    if sender_id == agent_id:
        return "我"
    if not conjunction_members:
        return "对方"
    if sender_id in labels:
        return labels[sender_id]
    member = f"成员{len(labels) + 1}"
    name = str((names or {}).get(sender_id, "")).strip()
    label = f"{name}({member})" if name and name in labels.values() else (name or member)
    labels[sender_id] = label
    return label


def speaker_labels(
    messages: Sequence[HistoryMessage],
    *,
    agent_id: str,
    conjunction_members: bool,
    names: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """按首次出现顺序给历史里的发言人编号（有显示名时用显示名）。

    单独暴露出来是为了让「最近对话」与「刚才这批消息」共用同一份编号：
    两边各自编号会出现"历史里是成员2、提问里是成员1"的错位，比不标更糟。
    """
    members: dict[str, str] = {}
    for item in messages:
        _speaker_for(item.sender_channel_user_id, agent_id, members, conjunction_members)
    if not names or not conjunction_members:
        return members
    resolved = {sender: str(names.get(sender) or "").strip() for sender in members}
    counts: dict[str, int] = {}
    for name in resolved.values():
        if name:
            counts[name] = counts.get(name, 0) + 1
    return {
        sender: (
            f"{resolved[sender]}({member})" if counts[resolved[sender]] > 1 else resolved[sender]
        )
        if resolved[sender]
        else member
        for sender, member in members.items()
    }


def speakers_label(
    messages: Sequence[HistoryMessage],
    *,
    agent_id: str,
    sender_ids: Sequence[str],
    conjunction_members: bool,
    names: Mapping[str, str] | None = None,
) -> str:
    """一批消息涉及哪些发言人（``成员2`` 或 ``成员2、成员3``）。

    与 :func:`addressed_label` 同一套规则，只是覆盖一批而不是一条。群聊里
    两个人接着说话时，只说"成员2这条消息"会让模型以为后面的内容也是成员2 说的。
    """
    labels = speaker_labels(
        messages,
        agent_id=agent_id,
        conjunction_members=conjunction_members,
        names=names,
    )
    found: list[str] = []
    for sender_id in sender_ids:
        name = _speaker_for(sender_id, agent_id, labels, conjunction_members, names)
        if name != "我" and name not in found:
            found.append(name)
    return "、".join(found)


#: 聚合等待最多重查几轮。有界是硬要求：单测里的 FixedClock 不前进，
#: 无界循环会直接挂死；生产环境上一个刷屏的会话也不能卡住整个 worker。
#: 4 轮够盖住「静默窗 6 秒 × 三连发」这种最常见的形态。
_MERGE_MAX_ROUNDS = 4

#: 轮次水位只回看这么久。她说话前 **2 分钟内**到达的消息算"她在打字时进来的"，
#: 归属上一轮；更早的仍然按新消息处理。
#:
#: 为什么需要有界：没有这个上界，一旦通道积压（或 worker 被卡住），她回一条之后
#: 会把几十分钟里所有积压的群消息一次性判成"已被回答"——那些问题里的确有没有
#: @ 她但确实在问她的，用户看到的是"我发了一堆它一句都没回"，而且日志里
#: 全是 `covered_by_turn`，看不出是积压导致的。生成 + 打字时长本来就在这个量级内。
TURN_COVER_WINDOW = timedelta(minutes=2)

#: 模型连续失败几次后进入"冷却"（秒）。冷却期内**非定向**消息直接收尾，
#: 定向消息照旧排队——被 @ 了就必须等，哪怕慢。
#:
#: 2026-11-24 实测：模型服务抖动 20 分钟，同会话决策延迟峰值 24 分钟、
#: 17:00 一次排空 250 条。逐条去撞一个已知挂掉的上游只会把积压放大。
LLM_FAILURE_THRESHOLD = 3
LLM_COOLDOWN_SECONDS = 60
LLM_COOLDOWN_REASON = "llm_unavailable_cooldown"

#: 「可以真 @ 谁」的回看长度。30 天是刻意的宽：群里"把 X 叫出来"问的是
#: "你认不认识他"，而不是"他刚才说话了吗"。名单只是候选，真正发不出去
#: 通道会按群成员表再核一次。
_MENTION_LOOKBACK = timedelta(days=30)

#: 候选上限。写进 Prompt 的名单太长会挤掉真正有用的上下文，
#: 而模型本来也不会去挑第 15 个人。
_MENTION_CANDIDATES = 12


def _has_non_text(items: Sequence[PendingMessage]) -> bool:
    """这批里有没有非文本消息（图片 / 语音 / 文件）。

    有就立即 flush、不再等静默：发一张图通常意味着"我说完了，看这个"，
    让这张图陪等 1.5 秒观感很差。OpenClaw 对所有渠道都是这么处理的。
    """
    return any(not _text_of(item.content) for item in items)


def _covered(turn: PendingTurn) -> tuple[str, ...]:
    """这一轮覆盖的消息，批尾在前——日志里先看到"回的哪条"。"""
    return (turn.tail.message_id, *(item.message_id for item in turn.merged))


@dataclass(frozen=True, kw_only=True)
class PendingTurn:
    """一批连发消息 = 一个「轮次」（W5 消息聚合）。

    ``items`` 按 ``(occurred_at, channel_sequence, message_id)`` 升序。
    ``tail`` 是真正被回复的那条——与 OpenClaw 一致：回复的线程 / 消息 ID 取
    **最新**那条，否则通道侧会把回复挂到批内第一条上，看起来像答非所问。

    ``dropped`` 是超出单批上限、这次没纳入的消息 ID。它们**仍然会被写进
    ``chat_actions``**（``merged_overflow``），否则会立刻变成下一批重来一遍。
    """

    items: tuple[PendingMessage, ...]
    dropped: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.items:
            raise InvalidValueError("PendingTurn 至少要有 1 条消息")

    @property
    def head(self) -> PendingMessage:
        return self.items[0]

    @property
    def tail(self) -> PendingMessage:
        return self.items[-1]

    @property
    def merged(self) -> tuple[PendingMessage, ...]:
        """同批中除尾条以外的消息。它们由尾条那次回复一并覆盖。"""
        return self.items[:-1]

    @property
    def sender_ids(self) -> tuple[str, ...]:
        seen: list[str] = []
        for item in self.items:
            if item.sender_channel_user_id not in seen:
                seen.append(item.sender_channel_user_id)
        return tuple(seen)

    def __len__(self) -> int:
        return len(self.items)


def select_turn(
    pending: Sequence[PendingMessage],
    *,
    head: PendingMessage,
    agent_id: str,
    max_messages: int,
    quiet_seconds: float = 0.0,
) -> PendingTurn:
    """挑出与 ``head`` 同属一批的消息。**纯函数，不看时钟。**

    "什么时候算这一批说完了"需要时钟，因此留在 worker 里；这里只回答
    "如果就到此为止，这一批是哪几条"。

    三条规则（逐条都有理由）：

    * **只取同一会话**：跨会话合并会让 A 群的上下文被用来回答 B 群；
    * **同一个人连发就并成一批**（不区分是否 directed）：换人、@／引用别人及控制指令截断；
    * **超上限取最后 N 条**：一个人刷 20 句时人也只回最后几句的要点，
      更早的记 ``merged_overflow`` 而不是悄悄丢掉。

    ``supplement`` 曾额外要求「批首必须 directed」。那让**群聊里同一个人的连发永不合并**：
    2026-11-25 实测鱼群「你看 / 露馅了 / [图]」三条 10 秒内的消息被拆成三轮，
    而私聊同样三条会合成一轮（``DIRECT`` 分支不截断）。图被单独当成一轮去回、
    或者被单独判 ``no_signal``，都是这个条件造成的。同一发送者 + 静默窗内
    本来就是"一个人连发"的定义，与"她要不要参与"无关。
    """
    limit = max(1, max_messages)
    same = [item for item in pending if item.conversation_id == head.conversation_id]
    if not any(item.message_id == head.message_id for item in same):
        # 正常不会发生（全局单飞保证 head 还没被决策），兜一层避免丢批
        same.insert(0, head)

    selected: list[PendingMessage] = []
    for item in same:
        if item.message_id != head.message_id and _is_nudge(item):
            break
        supplement = (
            bool(selected)
            and item.sender_channel_user_id == head.sender_channel_user_id
            and selected[-1].sender_channel_user_id == head.sender_channel_user_id
            and not _mentions_other(item.content, agent_id)
            and not _quotes_other(item.content, agent_id, item.sender_channel_user_id)
            and group_control(_text_of(item.content)) is None
            and 0 <= (item.occurred_at - selected[-1].occurred_at).total_seconds() <= quiet_seconds
            and quiet_seconds > 0
        )
        if (
            item.message_id != head.message_id
            and item.conversation_kind is not ConversationKind.DIRECT
            and not _is_directed(item, agent_id)
            and not supplement
        ):
            break
        selected.append(item)

    dropped = tuple(item.message_id for item in selected[:-limit]) if len(selected) > limit else ()
    kept = tuple(selected[-limit:])
    return PendingTurn(items=kept, dropped=dropped)


def select_interest_burst(
    pending: Sequence[PendingMessage],
    *,
    head: PendingMessage,
    agent_id: str,
    max_messages: int,
    quiet_seconds: float,
) -> PendingTurn:
    """挑出同一发言人的非 directed 群聊兴趣候选连发。

    这条选择器只服务兴趣接话；不能用它放宽普通群聊的同人补充边界。
    """
    if (
        head.conversation_kind is ConversationKind.DIRECT
        or _is_directed(head, agent_id)
        or _mentions_other(head.content, agent_id)
        or _quotes_other(head.content, agent_id, head.sender_channel_user_id)
        or quiet_seconds <= 0
    ):
        return PendingTurn(items=(head,))

    same = [item for item in pending if item.conversation_id == head.conversation_id]
    head_index = next(
        (index for index, item in enumerate(same) if item.message_id == head.message_id),
        None,
    )
    if head_index is None:
        same.insert(0, head)
        head_index = 0

    selected = [head]
    previous = head
    for item in same[head_index + 1 :]:
        if (
            item.sender_channel_user_id != head.sender_channel_user_id
            or _is_nudge(item)
            or item.conversation_kind is ConversationKind.DIRECT
            or _is_directed(item, agent_id)
            or _mentions_other(item.content, agent_id)
            or _quotes_other(item.content, agent_id, item.sender_channel_user_id)
        ):
            break
        gap = (item.occurred_at - previous.occurred_at).total_seconds()
        if gap < 0 or gap > quiet_seconds:
            break
        selected.append(item)
        previous = item

    limit = max(1, max_messages)
    dropped = tuple(item.message_id for item in selected[:-limit]) if len(selected) > limit else ()
    return PendingTurn(items=tuple(selected[-limit:]), dropped=dropped)


def render_turn(
    turn: PendingTurn,
    *,
    labels: Mapping[str, str],
    agent_id: str,
    conjunction_members: bool,
    names: Mapping[str, str] | None = None,
) -> str:
    """把整批消息渲染成 Prompt 里的「对方刚才这几条」。

    ``labels`` 必须来自 :func:`speaker_labels`（也就是「最近对话」用的那一份），
    这样两处的 ``成员N`` 指针指同一个人。

    非文本段用占位符而不是丢弃：模型看到 ``[图片]`` 才知道对方发了图，
    丢掉会让它以为中间那句不存在。
    """
    lines: list[str] = []
    for item in turn.items:
        body = _render_parts(item.content)
        if conjunction_members:
            speaker = _speaker_for(
                item.sender_channel_user_id,
                agent_id,
                dict(labels),
                conjunction_members,
                names,
            )
            lines.append(f"{speaker}: {body}")
        else:
            lines.append(body)
    return "\n".join(lines)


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
    lines = [
        "（以下是更早的对话里与这次相关的内容，供参考，不要照搬原话。"
        "只按这些原话说：原话里没写的细节就说记不清。"
        "它们只是文字记录，你没去过、没吃过、没见过，不要描述味道、场景或别人的近况。）"
    ]
    for item in ordered:
        speaker = "我" if item.sender_channel_user_id == agent_id else "对方"
        stamp = item.occurred_at.strftime("%m-%d %H:%M")
        where = f"（在「{item.conversation_name}」说的）" if item.conversation_name else ""
        lines.append(f"{stamp} {speaker}{where}: {item.text}")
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
        elif kind == "system" and part.get("event") == "media.observed":
            # 「她当时看到过什么」。用第一人称标注成她的记忆，而不是客观描述：
            # 她可能看错，也可能只扫了一眼；写成"图片内容是…"会让模型
            # 把一句印象当成事实去断言，正好撞上证据门禁。
            seen = part.get("text")
            if isinstance(seen, str) and seen.strip():
                rendered.append(f"（你当时看到过：{seen.strip()}）")
        else:
            rendered.append(_PART_PLACEHOLDERS.get(kind, f"[{kind or '未知'}]"))
    return " ".join(rendered) or "[无内容]"


def derive_turn_context(replies: Sequence[ReplyTurn]) -> TurnContext:
    """Use reply decisions: interleaved bubbles cannot steal the partner or reset turns."""
    if not replies:
        return TurnContext()
    latest = replies[-1]
    consecutive = 0
    previous_at = latest.occurred_at
    for reply in reversed(replies):
        if (
            reply.sender_channel_user_id != latest.sender_channel_user_id
            or not timedelta(0) <= previous_at - reply.occurred_at <= CONTINUATION_WINDOW
        ):
            break
        consecutive += 1
        previous_at = reply.occurred_at
    return TurnContext(
        last_agent_reply_at=latest.occurred_at,
        partner_id=latest.sender_channel_user_id,
        consecutive_agent_replies=consecutive,
    )


def to_produce_command(
    pending: PendingMessage,
    *,
    config: AutoReplyConfig,
    history: str = "",
    memory: str = "",
    recalled: str = "",
    forced_reply: str = "",
    system_action_code: str = "",
    use_old_memory: bool = True,
    allow_memory_learning: bool = True,
    evidence: tuple[EvidenceItem, ...] = (),
    memory_source_refs: tuple[str, ...] = (),
    delivery_source_message_ids: tuple[str, ...] = (),
    preference_source_messages: tuple[tuple[str, str], ...] = (),
    quota: SendQuotaDecision | None = None,
    addressed_to: str = "",
    interest_score: float = 0.0,
    batch: Sequence[PendingMessage] = (),
    batch_text: str = "",
    overflow: Sequence[str] = (),
    channel_user_id: str | None = None,
    turn: TurnContext | None = None,
    nudged: bool = False,
    preference: str = "",
    follow_up: str = "",
    proactive: bool = False,
    shadow: bool = False,
    images: tuple[LlmImage, ...] = (),
    image_error: str = "",
    media_note: str = "",
    mention_candidates: tuple[tuple[str, str], ...] = (),
) -> ProduceResponseCommand:
    """一条未决策的入站消息 → 一次回复请求。

    渠道侧已经完成格式转换（``mentions`` 里带 Agent 的 channel_user_id、
    ``quote`` 段带被引用者），这里**只读契约字段**，不读 ``ext``：
    契约明确写了 ext 仅供排障，核心逻辑不得依赖它。

    ``history`` 由 ``AutoReplyWorker`` 从 ``messages`` 表装配。为空时行为与
    以前一致（只有本条消息），因此这条改动是向后兼容的。

    ``pending`` 是**批尾**（真正被回复的那条）。``batch`` 是同批更早的消息，
    ``batch_text`` 是它们连同 ``pending`` 一起渲染好的整段正文（W5 消息聚合）。
    为空时退化成"一条消息一次回复"，与聚合上线前完全一致。
    """
    agent_id = config.agent_channel_user_id
    is_direct = pending.conversation_kind is ConversationKind.DIRECT
    items = (*batch, pending)
    # 批内任何一条 @ 了 Agent / 引用了 Agent，整批都算「冲着它说的」：
    # 只取批尾那一条会漏掉"@ 在前、追问在后"的常见顺序。
    mentioned = any(_mentions(item.content, agent_id) for item in items)
    replies_to_agent = any(_quotes_agent(item.content, agent_id) for item in items)
    text = batch_text or _text_of(pending.content)
    voice_modality = ""
    for item in reversed(items):
        if item.sender_channel_user_id != pending.sender_channel_user_id:
            continue
        voice_modality = message_voice_modality(
            _text_of(item.content),
            channel_type=item.channel_type,
            is_direct=is_direct,
            mentioned=_mentions(item.content, agent_id),
            agent_display_name=config.agent_display_name,
        )
        if voice_modality:
            break
    return ProduceResponseCommand(
        tenant_id=pending.tenant_id,
        images=images,
        image_error=image_error,
        media_note=media_note,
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
            text=text,
            sender_id=pending.sender_channel_user_id,
            is_direct_message=is_direct,
            mentioned=mentioned,
            replies_to_agent=replies_to_agent,
            interest_score=interest_score,
            nudged=nudged,
            mentions_other=(
                _mentions_other(pending.content, agent_id)
                or _quotes_other(pending.content, agent_id, pending.sender_channel_user_id)
            ),
            # 有 follow_up 说明这一轮是她自己挑起的（P5），不是对方找她。
            proactive=bool(follow_up),
        ),
        stable=StableBlocks(
            rules=config.rules_for(pending.conversation_kind),
            persona=config.persona,
            preferences=config.preferences,
            tool_contract=config.tool_contract,
        ),
        recent_messages=history,
        recalled_messages=recalled,
        forced_reply=forced_reply,
        system_action_code=system_action_code,
        conversation_segments_enabled=config.conversation_segments_enabled,
        evidence=evidence,
        delivery_source_message_ids=delivery_source_message_ids,
        memory_source_refs=tuple(
            dict.fromkeys(
                (
                    *memory_source_refs,
                    *(f"msg:{item.message_id}" for item in items),
                )
            )
        ),
        preference_source_messages=preference_source_messages
        or tuple((item.message_id, _text_of(item.content) or "") for item in items),
        # G1：工具上下文带可见范围（私聊/群聊、发言人、会话、时间）。
        # 关掉开关时为 ``None``，生成器走原来的单次调用路径。
        tool_context=(
            ToolContext(
                tenant_id=pending.tenant_id,
                channel_type=pending.channel_type,
                channel_instance_id=pending.channel_instance_id,
                conversation_id=pending.conversation_id,
                asker_channel_user_id=pending.sender_channel_user_id,
                direct=is_direct,
                now=pending.occurred_at,
                agent_id=agent_id,
            )
            if config.memory_tools_enabled and use_old_memory
            else None
        ),
        use_old_memory=use_old_memory,
        allow_memory_learning=allow_memory_learning,
        max_chars=(
            config.proactive_max_chars
            if proactive
            else config.max_chars_for(pending.conversation_kind)
        ),
        memory_source_fence_required=(
            config.memory_corrections_enabled or config.memory_privacy_controls_enabled
        ),
        quota=quota,
        addressed_to=addressed_to,
        merged_message_ids=tuple(item.message_id for item in batch),
        overflow_message_ids=tuple(overflow),
        batch_size=len(items),
        voice_modality=voice_modality,
        # 被引用的那段内容单列，不并进 signal.text（见 `_quoted_texts` 的说明）。
        quoted=_quote_context(items),
        mention_candidates=mention_candidates,
        # 「关于这个人的已知信息」。为空时行为与以前一致（纯本轮对话）。
        memory=memory,
        channel_user_id=channel_user_id,
        turn=turn,
        preference=preference,
        follow_up=follow_up,
        shadow=shadow,
        group_controls_enabled=config.group_controls_enabled,
    )


# ------------------------------------------------------------------- worker


class ResponseProducer(Protocol):
    async def handle(
        self, command: ProduceResponseCommand
    ) -> Result[ProduceResponseResult, DomainError]: ...

    async def abandon(self, command: ProduceResponseCommand, *, reason_code: str) -> None: ...


class _NullEncounters:
    """没有接触时间线时的空实现（`None` 语义在目录里不方便表达）。"""

    async def recent(self, **_: Any) -> tuple[()]:
        return ()

    async def resolve(self, **_: Any) -> tuple[()]:
        return ()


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
        produce: ResponseProducer,
        clock: Clock,
        config: AutoReplyConfig,
        learning_policy: MemoryLearningPolicyStore | None = None,
        personal_memory: PersonalMemory | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        memory: ConversationMemory | None = None,
        memory_corrector: MemorySourceCorrector | None = None,
        commitments: CommitmentMemoryManager | None = None,
        episodes: EpisodeMemoryManager | None = None,
        recall: EpisodicRecall | None = None,
        encounters: EncounterTracker | None = None,
        aliases: PersonAliasStore | None = None,
        forget_gate: MemoryForgetGate | None = None,
        budget: MonthlyBudgetExceeded | None = None,
        send_ledger: SendLedgerQuery | None = None,
        reflection: ReflectionRunner | None = None,
        nudge: NudgeResponder | None = None,
        preferences: PreferenceService | None = None,
        admin_gate: AccessAdminGate | None = None,
        role_consent: RoleConsentWriter | None = None,
        image_store: ImageStore | None = None,
        tracer: Tracer | None = None,
        nudge_expression: NudgeExpressionGenerator | None = None,
        named_people: NamedPeopleQuery | None = None,
        display_names: ChannelDisplayNames | None = None,
        knowledge: KnowledgeService | None = None,
        directory: PersonDirectory | None = None,
        defer_observations: bool = False,
    ) -> None:
        self._source = source
        self._tracer = tracer
        self._history = history
        self._produce = produce
        self._clock = clock
        self._config = config
        self._sleep: Callable[[float], Awaitable[None]] = sleep or asyncio.sleep
        self._memory = memory
        self._memory_corrector = memory_corrector
        self._commitments = commitments
        self._episodes = episodes
        self._recall = recall
        #: ``None`` = 不记录接触时间线，跨会话"最近认识谁"关闭（与引入前逐字一致）。
        self._encounters = encounters
        #: ``None`` = 不学习称呼（只能认得 wxid）。
        self._aliases = aliases
        self._forget_gate = forget_gate
        self._admin_gate = admin_gate
        self._role_consent = role_consent
        self._image_store = image_store
        self._budget = budget
        self._send_ledger = send_ledger
        self._quota = SendQuotaPolicy(config.quota)
        #: ``None`` = 不做反思。反思是**后台增强**，没有它回复照样工作。
        self._reflection = reflection
        #: ``None`` = 拍一拍走普通决策（不特殊处理）。
        self._nudge = nudge
        self._nudge_expression = nudge_expression
        #: ``None`` = 不按名字补画像（群里被问"X 是谁"就只能说不知道）。
        self._named_people = named_people
        #: 「这个人是谁」的唯一入口。``None`` 时按已注入的零件懒构造同一个实现。
        self._directory = directory
        #: ``None`` = 群聊历史只有「成员N」，看不出谁是谁。
        self._display_names = display_names
        #: ``None`` = 不注入授知库（只能靠上下文硬记）。
        self._knowledge = knowledge
        self._learning_policy = learning_policy
        self._personal_memory = personal_memory
        self._defer_observations = defer_observations
        #: ``None`` = 她没有偏好（不主动插话）。
        self._preferences = preferences
        #: 模型连续失败计数与冷却截止（进程内即可：它只影响"这一分钟内别硬撞"）。
        self._llm_failures = 0
        self._llm_cooldown_until: datetime | None = None

    def _llm_cooling_down(self, now: datetime) -> bool:
        return self._llm_cooldown_until is not None and now < self._llm_cooldown_until

    def _asks_her(self, message: PendingMessage) -> bool:
        """这条消息是不是冲她来的（@ / 引用 / 私聊）。冷却期里这些照旧处理。"""
        if message.conversation_kind is ConversationKind.DIRECT:
            return True
        return _is_directed(message, self._config.agent_channel_user_id)

    def _memory_control(self, item: PendingMessage) -> MemoryControl:
        if (
            self._config.memory_privacy_controls_enabled
            and item.conversation_kind is ConversationKind.DIRECT
        ):
            return memory_control(_text_of(item.content) or "")
        return MemoryControl()

    def _record_llm_failure(self, now: datetime) -> None:
        self._llm_failures += 1
        if self._llm_failures < LLM_FAILURE_THRESHOLD:
            return
        self._llm_cooldown_until = now + timedelta(seconds=LLM_COOLDOWN_SECONDS)
        self._llm_failures = 0
        structlog.get_logger(__name__).warning(
            "auto_reply.llm_cooldown_open",
            seconds=LLM_COOLDOWN_SECONDS,
        )

    def _record_llm_success(self) -> None:
        self._llm_failures = 0
        self._llm_cooldown_until = None

    async def run_once(self) -> AutoReplyTick:
        now = self._clock.now()
        # 预算闸在扫描之前：这个月已经超了就别再花钱生成。
        # 精确管理命令/待确认操作不调模型，预算耗尽时仍可用；自然语言命令与普通回复仍受预算约束。
        budget_allowed = self._budget is None or await self._budget.allows()
        pending = await self._source.find_pending(
            since=now - timedelta(seconds=self._config.lookback_seconds),
            exclude_sender=self._config.agent_channel_user_id,
            limit=self._config.batch_limit,
        )
        if not pending:
            if not budget_allowed:
                return AutoReplyTick(error="budget_exhausted")
            # 没有待决策的消息 = 没有人刚找她。这正是"她可以自己开口"的时机
            # （P5）——话头悬着没人接，才是真人补位的时候，而不是"到点了"。
            return await self._follow_up_once(now)

        with observe_span(
            self._tracer,
            "conversation.turn",
            {
                "tenant_id": pending[0].tenant_id,
                "conversation_id": pending[0].conversation_id,
                "message_id": pending[0].message_id,
            },
        ) as span:
            result = await self._process_pending(pending, now, budget_allowed=budget_allowed)
            if span is not None:
                span.set_attributes(
                    {
                        "reason_code": result.reason_code or "",
                        "error_code": result.error or "",
                        "replied": result.replied,
                    }
                )
            return result

    async def _process_pending(
        self, pending: Sequence[PendingMessage], now: datetime, *, budget_allowed: bool
    ) -> AutoReplyTick:
        # 一次只处理最早的那个**轮次**：并发决定会让多条回复同时涌向通道，
        # 那正是风控最敏感的模式。注意「一次」的单位是轮次不是消息（W5）：
        # 同一个人连发的几条会合并成一次生成、一条回复。
        head = pending[0]

        # 拍一拍走独立分支：**不烧模型、不参与聚合**（它不是一句话）。
        # 必须在 think_delay 之前——轻互动不该背着"读消息再想"的延迟。
        # 只处理"拍的是她"的那些：别人互相拍跟这段对话无关（靠 mentions 判定）。
        if _is_nudge(head):
            return await self._decide_nudge(
                head, now=now, scanned=len(pending), budget_allowed=budget_allowed
            )

        # 拟人延迟**不在这里**了：它只在"确定要说话"之后才付（见 ``ReplyPipeline``）。
        # 放在这里会让每条"决定不接"的消息也白等 2~8 秒，而那段时间在用户侧
        # 完全不可见，只是占着单会话串行 lane。

        if self._admin_gate is not None:
            try:
                admin_intercept = await self._admin_gate.intercept(
                    AdminMessageContext(
                        tenant_id=head.tenant_id,
                        channel_type=head.channel_type,
                        channel_instance_id=head.channel_instance_id,
                        conversation_id=head.conversation_id,
                        sender_channel_user_id=head.sender_channel_user_id,
                        message_id=head.message_id,
                        is_direct_message=head.conversation_kind is ConversationKind.DIRECT,
                        text=_text_of(head.content) or "",
                        occurred_at=head.occurred_at,
                    ),
                    allow_natural_language=budget_allowed,
                )
            except (AccessPolicyNotReadyError, AccessStoreUnavailableError) as access_error:
                return AutoReplyTick(
                    scanned=len(pending),
                    message_id=head.message_id,
                    error=access_error.code,
                )
            if admin_intercept is not None:
                if admin_intercept.reason_code == "admin_confirmation_missing":
                    # A bare confirmation may belong to another deterministic workflow.
                    forget = await self._intercept_forget(head)
                    if forget is not None:
                        return await self._handle_forced(head, forget, scanned=len(pending))
                    commitment = await self._intercept_commitment(head)
                    if commitment is not None:
                        return await self._handle_forced(head, commitment, scanned=len(pending))
                if admin_intercept.reply is None:
                    command = to_produce_command(
                        head,
                        config=self._config,
                        system_action_code=admin_intercept.reason_code,
                    )
                    await self._produce.abandon(command, reason_code=admin_intercept.reason_code)
                    return AutoReplyTick(
                        scanned=len(pending),
                        message_id=head.message_id,
                        replied=False,
                        reason_code=admin_intercept.reason_code,
                        covered=(head.message_id,),
                    )
                return await self._handle_forced(head, admin_intercept, scanned=len(pending))

        if (
            self._config.group_controls_enabled
            and head.conversation_kind is ConversationKind.GROUP
            and _is_directed(head, self._config.agent_channel_user_id)
            and group_control(_text_of(head.content)) is not None
        ):
            result = await self._produce.handle(to_produce_command(head, config=self._config))
            if isinstance(result, Err):
                return AutoReplyTick(
                    scanned=len(pending), message_id=head.message_id, error=result.error.code
                )
            return AutoReplyTick(
                scanned=len(pending),
                message_id=head.message_id,
                replied=result.value.sendable,
                reason_code=result.value.outcome.decision.reason.value,
                covered=(head.message_id,),
            )

        role_result = await self._intercept_role_consent(head)
        if role_result is not None:
            return await self._handle_forced(head, role_result, scanned=len(pending))

        if self._personal_memory is not None:
            personal = await self._personal_memory.intercept(
                head, text=_text_of(head.content) or "", now=now
            )
            if personal is not None:
                return await self._handle_forced(head, personal, scanned=len(pending))

        if not budget_allowed:
            return AutoReplyTick(error="budget_exhausted")

        # 遗忘门逐条判定，**绝不合并**：确认/取消的判据是"整句就是短词"，
        # 和别的话拼在一起就永远命中不了（W5 边界规则 5）。
        intercept = await self._intercept_forget(head)
        if intercept is not None:
            return await self._handle_forced(head, intercept, scanned=len(pending))
        commitment_intercept = await self._intercept_commitment(head)
        if commitment_intercept is not None:
            return await self._handle_forced(head, commitment_intercept, scanned=len(pending))

        interest_burst = self._uses_interest_burst(head)
        if not self._memory_control(head).command_only and await self._covered_by_turn(head):
            # 她在打字期间到达的消息：已经属于上一轮，只留痕、不再生成一遍。
            # 放在确定性拦截（遗忘/承诺/群控）**之后**：那些是命令，不能因为
            # "她刚说过话"就被吞掉。
            await self._produce.abandon(
                to_produce_command(head, config=self._config),
                reason_code=TURN_COVERED_REASON,
            )
            return AutoReplyTick(
                scanned=len(pending),
                message_id=head.message_id,
                replied=False,
                reason_code=TURN_COVERED_REASON,
                covered=(head.message_id,),
            )
        if self._llm_cooling_down(now) and not self._asks_her(head):
            # 模型连续失败中：非定向消息先记一笔收尾，别让它们排队等一个
            # 必然失败的生成长达几十分钟（2026-11-24 决策延迟峰值 24 分钟
            # 就是这么来的）。**定向消息不在此列**——被 @ 就得等，宁可慢。
            await self._produce.abandon(
                to_produce_command(head, config=self._config),
                reason_code=LLM_COOLDOWN_REASON,
            )
            return AutoReplyTick(
                scanned=len(pending),
                message_id=head.message_id,
                replied=False,
                reason_code=LLM_COOLDOWN_REASON,
                covered=(head.message_id,),
            )
        with observe_span(self._tracer, "conversation.aggregate"):
            turn = await self._resolve_turn(head)
        now = self._clock.now()
        if self._config.reconcile_shadow:
            await self._log_reconcile_shadow(head, turn, now=now)
        if turn.tail.message_id != head.message_id:
            role_result = await self._intercept_role_consent(turn.tail)
            if role_result is not None:
                return await self._handle_forced(turn.tail, role_result, scanned=len(pending))
            if self._personal_memory is not None:
                personal = await self._personal_memory.intercept(
                    turn.tail, text=_text_of(turn.tail.content) or "", now=now
                )
                if personal is not None:
                    return await self._handle_forced(turn.tail, personal, scanned=len(pending))
            tail_intercept = await self._intercept_forget(turn.tail)
            if tail_intercept is not None:
                # 批尾才是遗忘请求/确认：只处理它，前面几条留给下一轮。
                # 宁可少合并一次，也不能把「确认」当成普通闲聊回掉。
                return await self._handle_forced(turn.tail, tail_intercept, scanned=len(pending))
            tail_commitment = await self._intercept_commitment(turn.tail)
            if tail_commitment is not None:
                return await self._handle_forced(turn.tail, tail_commitment, scanned=len(pending))

        item = turn.tail
        merged = turn.merged
        controls = tuple(self._memory_control(member) for member in turn.items)
        stop_write = any(control.stop_write for control in controls)
        use_old_memory = not any(control.stop_read for control in controls)
        if (
            self._personal_memory is not None
            and item.conversation_kind is ConversationKind.DIRECT
            and use_old_memory
            and not stop_write
            and len(turn) == 1
            and (question := _text_of(item.content))
            and detect_teaching(question) is None
        ):
            confirmation = await self._personal_memory.confirmation_prompt(item, now=now)
            if confirmation is not None:
                return await self._handle_forced(item, confirmation, scanned=len(pending))
        turn_ids = tuple(member.message_id for member in turn.items)
        blocked = frozenset(turn_ids) if stop_write else frozenset()
        with observe_span(
            self._tracer,
            "conversation.memory_policy",
            {"old_memory_allowed": use_old_memory},
        ) as span:
            if self._learning_policy is not None:
                if stop_write:
                    await self._learning_policy.block(
                        conversation_id=item.conversation_id,
                        message_ids=(*turn_ids, *turn.dropped),
                    )
                blocked |= await self._learning_policy.blocked(
                    conversation_id=item.conversation_id, message_ids=turn_ids
                )
            learning_items = tuple(
                member
                for member, control in zip(turn.items, controls, strict=True)
                if member.message_id not in blocked and not control.command_only
            )
            if span is not None:
                span.set_attribute("learning_allowed_sources", len(learning_items))
                span.set_attribute("learning_blocked_sources", len(blocked))
        ack = ""
        if all(control.command_only for control in controls):
            if stop_write and not use_old_memory:
                ack = "好，这轮不记，也不使用旧记忆。"
            elif stop_write:
                ack = "好，这轮不记。"
            else:
                ack = "好，这轮只看你现在说的。"
        with observe_span(self._tracer, "conversation.knowledge_learn"):
            # 授知学习是**增强项**：它只影响"她以后能不能背出来"，
            # 所以失败只留 warning，不能让一条能正常发出的回复因此消失。
            await self._learn_knowledge(learning_items, now=now)
        with observe_span(self._tracer, "conversation.history"):
            history, history_messages, speaker_names = (
                await self._load_history(item, cursor_message=turn.head)
                if use_old_memory
                else ("", (), {})
            )
        history_source_message_ids = tuple(
            sorted(
                {
                    source_id
                    for message in history_messages
                    for source_id in message.source_message_ids
                }
            )
        )
        if (
            use_old_memory
            and self._config.memory_corrections_enabled
            and self._memory_corrector is not None
            and len(turn.items) == 1
        ):
            correction_source = _quoted_correction_source(item, history_messages)
            if correction_source is not None:
                try:
                    changed = await self._memory_corrector.invalidate_source(
                        tenant_id=item.tenant_id,
                        channel_type=item.channel_type,
                        channel_instance_id=item.channel_instance_id,
                        channel_user_id=item.sender_channel_user_id,
                        source_message_id=correction_source.message_id,
                        correction_message_id=item.message_id,
                        at=item.occurred_at,
                    )
                except Exception as exc:
                    structlog.get_logger(__name__).warning(
                        "auto_reply.memory_correction_failed",
                        message_id=item.message_id,
                        source_message_id=correction_source.message_id,
                        error=str(exc),
                    )
                    return AutoReplyTick(
                        scanned=len(pending),
                        message_id=item.message_id,
                        error="memory_correction_failed",
                    )
                structlog.get_logger(__name__).info(
                    "auto_reply.memory_source_corrected",
                    message_id=item.message_id,
                    source_message_id=correction_source.message_id,
                    changed_facts=changed,
                )
                history_messages = tuple(
                    message
                    for message in history_messages
                    if message.message_id != correction_source.message_id
                )
                history = render_history(
                    history_messages,
                    agent_id=self._config.agent_channel_user_id,
                    conjunction_members=item.conversation_kind is not ConversationKind.DIRECT,
                    names=speaker_names,
                )
        memory_source_refs_before: tuple[str, ...] = ()
        if use_old_memory and self._config.memory_corrections_enabled:
            try:
                memory_source_refs_before = await self._memory_source_refs(item)
            except Exception as exc:
                structlog.get_logger(__name__).warning(
                    "auto_reply.memory_source_snapshot_failed",
                    message_id=item.message_id,
                    error_type=type(exc).__name__,
                )
                return AutoReplyTick(
                    scanned=len(pending),
                    message_id=item.message_id,
                    error="memory_source_snapshot_failed",
                )
            memory_source_refs_before = tuple(
                sorted(
                    {
                        *memory_source_refs_before,
                        *(f"msg:{source_id}" for source_id in history_source_message_ids),
                    }
                )
            )
        history_ids = tuple(message.message_id for message in history_messages)
        episode_recall = EpisodeRecall()
        if use_old_memory and self._episodes is not None:
            # Protect all members before any memory enters the model, not just the batch tail.
            for member in turn.items:
                await self._episodes.protect(member)
            try:
                with observe_span(self._tracer, "conversation.episode_recall"):
                    episode_recall = await self._episodes.recall(item, now=now)
            except Exception as exc:
                structlog.get_logger(__name__).warning(
                    "auto_reply.episode_recall_failed", error=str(exc)
                )
        profile_evidence: tuple[EvidenceItem, ...] = ()
        profile_sources: tuple[str, ...] = ()
        memory = ""
        with observe_span(self._tracer, "conversation.memory_read") as span:
            if use_old_memory and self._config.memory_privacy_controls_enabled:
                memory, profile_evidence, profile_sources = await self._authorized_profile(
                    item, speaker_names=speaker_names
                )
            elif use_old_memory:
                memory = await self._describe_memory(item)
            if span is not None:
                span.set_attributes(
                    {
                        "scoped_profile_facts": len(profile_evidence),
                        "scoped_profile_sources": len(profile_sources),
                    }
                )
        with observe_span(self._tracer, "conversation.world_memory"):
            world_memory = await self._world_memory(item) if use_old_memory else ""
        if world_memory:
            memory = "\n\n".join(part for part in (memory, world_memory) if part)
        commitment_memory = await self._describe_commitments(item) if use_old_memory else ""
        if commitment_memory:
            memory = "\n\n".join(part for part in (memory, commitment_memory) if part)
        knowledge_refs: set[str] = set()
        knowledge_delivery_sources: set[str] = set()
        knowledge_memory = (
            await self._knowledge_memory(
                item,
                record_sources=knowledge_refs.update,
                record_delivery_sources=knowledge_delivery_sources.update,
                allow_confirmation=not stop_write,
            )
            if use_old_memory
            else ""
        )
        if knowledge_memory:
            memory = "\n\n".join(part for part in (memory, knowledge_memory) if part)
        with observe_span(self._tracer, "conversation.message_recall"):
            recalled, recalled_hits = (
                await self._recall_messages(item, history_ids=history_ids)
                if use_old_memory
                else ("", ())
            )
        if episode_recall.text:
            recalled = "\n\n".join(part for part in (recalled, episode_recall.text) if part)
        evidence = await self._evidence_pool(
            item,
            current_messages=turn.items,
            history_messages=history_messages,
            recalled_hits=recalled_hits,
            include_memory=use_old_memory and not self._config.memory_privacy_controls_enabled,
            profile_evidence=profile_evidence,
        )
        evidence = (*evidence, *episode_recall.evidence)
        memory_source_refs = tuple(sorted(knowledge_refs))
        if use_old_memory and self._config.memory_corrections_enabled:
            try:
                memory_source_refs_after = await self._memory_source_refs(item)
            except Exception as exc:
                structlog.get_logger(__name__).warning(
                    "auto_reply.memory_source_snapshot_failed",
                    message_id=item.message_id,
                    error_type=type(exc).__name__,
                )
                return AutoReplyTick(
                    scanned=len(pending),
                    message_id=item.message_id,
                    error="memory_source_snapshot_failed",
                )
            memory_source_refs_after = tuple(
                sorted(
                    {
                        *memory_source_refs_after,
                        *(f"msg:{source_id}" for source_id in history_source_message_ids),
                    }
                )
            )
            if memory_source_refs_before != memory_source_refs_after:
                structlog.get_logger(__name__).info(
                    "auto_reply.memory_sources_changed_before_generation",
                    message_id=item.message_id,
                )
                return AutoReplyTick(
                    scanned=len(pending),
                    message_id=item.message_id,
                    error="memory_sources_changed",
                )
            causal_source_ids = tuple(
                sorted(
                    {
                        *history_source_message_ids,
                        *profile_sources,
                        *(
                            source_id
                            for recalled_hit in recalled_hits
                            for source_id in recalled_hit.source_message_ids
                        ),
                    }
                )
            )
            memory_reader = self._memory
            verify_source_ids = {*causal_source_ids, *profile_sources}
            if verify_source_ids:
                if memory_reader is None:
                    structlog.get_logger(__name__).warning(
                        "auto_reply.causal_sources_unverifiable",
                        message_id=item.message_id,
                    )
                    return AutoReplyTick(
                        scanned=len(pending),
                        message_id=item.message_id,
                        error="causal_sources_unverifiable",
                    )
                try:
                    for source_id in sorted(verify_source_ids):
                        if await memory_reader.source_invalidated(
                            tenant_id=item.tenant_id,
                            source_message_id=source_id,
                        ):
                            structlog.get_logger(__name__).info(
                                "auto_reply.causal_source_invalidated",
                                message_id=item.message_id,
                            )
                            return AutoReplyTick(
                                scanned=len(pending),
                                message_id=item.message_id,
                                error="causal_source_invalidated",
                            )
                except Exception as exc:
                    structlog.get_logger(__name__).warning(
                        "auto_reply.causal_source_check_failed",
                        message_id=item.message_id,
                        error_type=type(exc).__name__,
                    )
                    return AutoReplyTick(
                        scanned=len(pending),
                        message_id=item.message_id,
                        error="causal_source_check_failed",
                    )
            memory_source_refs = tuple(
                sorted(
                    {
                        *(
                            ref
                            for ref in memory_source_refs_after
                            if not self._config.memory_privacy_controls_enabled
                            or not ref.startswith("msg:")
                        ),
                        *knowledge_refs,
                        *(f"msg:{source_id}" for source_id in causal_source_ids),
                    }
                )
            )
        try:
            replies = (
                await self._history.recent_reply_turns(
                    conversation_id=item.conversation_id,
                    cursor=HistoryCursor.of(turn.head),
                    since=now - CONTINUATION_WINDOW * CONTINUATION_MAX_TURNS,
                    limit=CONTINUATION_MAX_TURNS,
                )
                if item.conversation_kind is ConversationKind.GROUP
                else ()
            )
        except Exception as exc:
            structlog.get_logger(__name__).exception(
                "auto_reply.reply_turns_failed",
                conversation_id=item.conversation_id,
                error=str(exc),
            )
            return AutoReplyTick(
                scanned=len(pending), message_id=item.message_id, error="reply_turns_unavailable"
            )
        turn_context = derive_turn_context(replies)
        turn_messages = (*merged, item)
        continuation = (
            item.conversation_kind is not ConversationKind.DIRECT
            and not any(
                _is_directed(message, self._config.agent_channel_user_id)
                for message in turn_messages
            )
            and not any(
                (
                    _mentions_other(message.content, self._config.agent_channel_user_id)
                    or _quotes_other(
                        message.content,
                        self._config.agent_channel_user_id,
                        message.sender_channel_user_id,
                    )
                )
                for message in turn_messages
            )
            and is_continuation(
                speaker_id=item.sender_channel_user_id,
                now=now,
                context=turn_context,
            )
        )
        quota = await self._quota_decision(item, now, continuation=continuation)
        snapshot = PreferenceSnapshot()
        if use_old_memory:
            snapshot = (
                await self._preference_snapshot_for_turn(turn)
                if interest_burst
                else await self._preference_snapshot(item)
            )
        if self._config.memory_corrections_enabled and snapshot.source_message_ids:
            if self._memory is None:
                structlog.get_logger(__name__).warning(
                    "auto_reply.preference_sources_unverifiable",
                    message_id=item.message_id,
                )
                return AutoReplyTick(
                    scanned=len(pending),
                    message_id=item.message_id,
                    error="preference_sources_unverifiable",
                )
            try:
                for source_message_id in snapshot.source_message_ids:
                    if await self._memory.source_invalidated(
                        tenant_id=item.tenant_id,
                        source_message_id=source_message_id,
                    ):
                        structlog.get_logger(__name__).info(
                            "auto_reply.preference_source_invalidated",
                            message_id=item.message_id,
                        )
                        return AutoReplyTick(
                            scanned=len(pending),
                            message_id=item.message_id,
                            error="preference_source_invalidated",
                        )
            except Exception as exc:
                structlog.get_logger(__name__).warning(
                    "auto_reply.preference_source_check_failed",
                    message_id=item.message_id,
                    error_type=type(exc).__name__,
                )
                return AutoReplyTick(
                    scanned=len(pending),
                    message_id=item.message_id,
                    error="preference_source_check_failed",
                )
            memory_source_refs = tuple(
                dict.fromkeys(
                    (
                        *memory_source_refs,
                        *(f"msg:{item}" for item in snapshot.source_message_ids),
                    )
                )
            )
        # 命中分同时用于两件事：参与决策（要不要开口）与注入（她会怎么反应）。
        # 注意"被拦住"只影响**要不要开口**，不影响注入：那条消息 @ 了别人时
        # 她不该插嘴，但如果里面踩了她的雷，她仍然该知道自己被踩了。
        blocker = self._chime_in_blocker(
            item,
            history_messages,
            now=now,
            current_message_count=len(turn) + len(turn.dropped) if interest_burst else 1,
        )
        interest = (
            snapshot.hit.score
            if self._config.interest_open
            and blocker is None
            and snapshot.hit is not None
            and self._preferences is not None
            and self._preferences.should_chime_in(snapshot.hit)
            else 0.0
        )
        if blocker is not None and snapshot.hit is not None and self._config.interest_open:
            structlog.get_logger(__name__).info(
                "auto_reply.chime_in_blocked",
                reason=blocker,
                pref=snapshot.hit.pref_id,
                score=round(snapshot.hit.score, 3),
            )
        preference_hint = snapshot.render_hint()
        # 群聊才标「谁在问」：私聊只有两个人，标了反而啰嗦
        conjunction = item.conversation_kind is not ConversationKind.DIRECT
        batch_text = ""
        if len(turn) > 1:
            addressed = speakers_label(
                history_messages,
                agent_id=self._config.agent_channel_user_id,
                sender_ids=turn.sender_ids,
                conjunction_members=conjunction,
                names=speaker_names,
            )
            batch_text = render_turn(
                turn,
                labels=speaker_labels(
                    history_messages,
                    agent_id=self._config.agent_channel_user_id,
                    conjunction_members=conjunction,
                    names=speaker_names,
                ),
                agent_id=self._config.agent_channel_user_id,
                conjunction_members=conjunction,
                names=speaker_names,
            )
        else:
            addressed = addressed_label(
                history_messages,
                agent_id=self._config.agent_channel_user_id,
                sender_id=item.sender_channel_user_id,
                conjunction_members=conjunction,
                names=speaker_names,
            )
        # 能真 @ 的人 = **这个群里有过的人**（近 30 天说过话）+ 有显示名，排除她自己。
        #
        # 为什么不能只用 `speaker_names`（最近十几条历史的发言人）：2026-11-24
        # 实测，用户让她 @ 李孬蛋，她答「@不了，他不在我能叫到的名单里」——
        # 李孬蛋在那个群有 400+ 条历史消息，只是当天没说话。
        # **认识一个人和刚跟他说过话是两件事。**
        #
        # 名单仍然只是"建议给模型的候选"：通道发送前会按微信群成员表再核一次
        # 名字，不在群里就退回普通文本——所以放宽候选不会 @ 到群外的人。
        mention_candidates = (
            await self._mention_candidates(item, speaker_names)
            if self._config.mention_enabled
            else ()
        )
        images, image_error, media_note = (
            await load_images(
                turn.items,
                history_messages,
                store=self._image_store,
                at=now,
                max_images=self._config.vision_max_images,
                agent_id=self._config.agent_channel_user_id,
                follow_up_text=batch_text or _text_of(item.content) or "",
            )
            if (
                any(
                    _is_directed(member, self._config.agent_channel_user_id)
                    for member in turn.items
                )
                or continuation
            )
            else ((), "", "")
        )
        command = to_produce_command(
            item,
            config=self._config,
            images=images,
            image_error=image_error,
            media_note=media_note,
            history=history,
            memory=memory,
            recalled=recalled,
            evidence=evidence,
            memory_source_refs=memory_source_refs,
            delivery_source_message_ids=tuple(
                sorted({*profile_sources, *knowledge_delivery_sources})
            ),
            forced_reply=ack,
            system_action_code="memory_turn_control" if ack else "",
            use_old_memory=use_old_memory,
            allow_memory_learning=len(learning_items) == len(turn.items),
            preference_source_messages=tuple(
                (member.message_id, _text_of(member.content) or "") for member in turn.items
            ),
            quota=quota,
            addressed_to="" if item.conversation_kind is ConversationKind.DIRECT else addressed,
            interest_score=interest,
            batch=merged,
            batch_text=batch_text,
            overflow=turn.dropped,
            channel_user_id=item.sender_channel_user_id,
            # 决策账本提供对象与轮数，不依赖发送后的微信回采时机。
            turn=turn_context,
            nudged=_is_nudge(item),
            preference=preference_hint,
            # 有命中分 = 这一轮是"她自己想说话"，不是对方找她。
            proactive=interest > 0.0 and not continuation,
            shadow=interest > 0.0 and not continuation and self._config.interest_shadow,
            mention_candidates=mention_candidates,
        )
        if self._short_voice_turn(turn):
            command = replace(command, short_voice_reply=True)
        result = await self._produce.handle(command)
        if isinstance(result, Err):
            error = result.error
            if error.code == "llm_unavailable":
                self._record_llm_failure(now)
            addressed_here = any(
                _is_directed(member, self._config.agent_channel_user_id) for member in turn.items
            ) or (item.conversation_kind is ConversationKind.DIRECT)
            if error.retryable or addressed_here:
                # 上游抖动：保持 pending，下一轮再试。静默吞消息比多花几次调用糟。
                #
                # **"这条消息是冲她来的"也走这条路**：模型输出不合协议、上游返回
                # 坏 body 这类"不可重试"的判断，对一条 @ 她或私聊的消息并不成立
                # ——宁可多试两次（``max_attempts`` 兜底），也不能"被点名却不回"。
                # 2026-11-24 实测有两条 @ 她的消息就是这么被永久丢掉的。
                return AutoReplyTick(
                    scanned=len(pending),
                    message_id=item.message_id,
                    error=error.code,
                )
            # 不可重试（如模型输出不合协议）：标记为已决策，切断重试风暴。
            # 整批一起标记——否则同批的消息会各重试一次，风暴乘以批大小。
            await self._produce.abandon(command, reason_code=f"generation_failed:{error.code}")
            return AutoReplyTick(
                scanned=len(pending),
                message_id=item.message_id,
                replied=False,
                reason_code=f"generation_failed:{error.code}",
                covered=_covered(turn),
                merged=len(merged),
            )

        # 抽取与索引放在回复落库**之后**，且不改变本次返回结果：
        # 记忆是增强项，失败不该影响"这条消息已经处理过"这个事实。
        # 逐条做（不是只做批尾）：批内每句话都可能有可抽取的事实，
        # 只处理批尾等于把同批其他消息的内容挡在记忆之外。
        self._record_llm_success()
        if not self._defer_observations:
            for member in learning_items:
                await self.observe_persisted_message(
                    member,
                    history_messages=history_messages,
                    history=history,
                    now=now,
                )
            # 反思放在最后：回复已经在 outbox 里了，通道会自己取走。
            if item in learning_items:
                learning_history_messages, learning_history = await self._learning_history(
                    item, history_messages, history
                )
                with observe_span(
                    self._tracer,
                    "conversation.reflect",
                    {"message_id": item.message_id},
                ):
                    await self._reflect(item, learning_history_messages, learning_history)

        return AutoReplyTick(
            scanned=len(pending),
            message_id=item.message_id,
            replied=result.value.sendable,
            reason_code=reason_code(result.value.outcome),
            covered=_covered(turn),
            merged=len(merged),
        )

    async def observe_persisted_message(
        self,
        item: PendingMessage,
        *,
        history_messages: Sequence[HistoryMessage] | None = None,
        history: str | None = None,
        now: datetime | None = None,
        include_reflection: bool = False,
        raise_on_failure: bool = False,
    ) -> None:
        """Run the idempotent post-decision observers for a durable enhancement task."""
        control = self._memory_control(item)
        if (
            control.stop_write
            or control.command_only
            or (
                self._learning_policy is not None
                and await self._learning_policy.blocked(
                    conversation_id=item.conversation_id, message_ids=(item.message_id,)
                )
            )
        ):
            structlog.get_logger(__name__).info(
                "auto_reply.memory_learning_blocked", message_id=item.message_id
            )
            return
        if history_messages is None or history is None:
            if self._config.history_limit > 0:
                history_messages = await self._eligible_echoes(
                    item,
                    await self._history.recent_messages(
                        conversation_id=item.conversation_id,
                        cursor=HistoryCursor.of(item),
                        limit=self._config.history_limit,
                    ),
                )
                history = render_history(
                    history_messages,
                    agent_id=self._config.agent_channel_user_id,
                    conjunction_members=item.conversation_kind is not ConversationKind.DIRECT,
                    names=await self._speaker_names(item, history_messages),
                )
            else:
                history_messages, history = (), ""
        history_messages, history = await self._learning_history(item, history_messages, history)
        if self._memory is not None:
            try:
                blocked = await self._memory.source_invalidated(
                    tenant_id=item.tenant_id, source_message_id=item.message_id
                )
            except Exception as exc:
                if raise_on_failure:
                    raise
                structlog.get_logger(__name__).warning(
                    "auto_reply.source_state_failed", message_id=item.message_id, error=str(exc)
                )
                return
            if blocked:
                structlog.get_logger(__name__).info(
                    "auto_reply.source_replay_blocked", message_id=item.message_id
                )
                return
        if image_failure(item.content):
            if include_reflection:
                await self._reflect(
                    item,
                    history_messages,
                    history,
                    raise_on_failure=raise_on_failure,
                )
            return
        observed_at = now or self._clock.now()
        if self._knowledge is not None:
            await self._knowledge.repair_derived_facts(item, raise_on_failure=raise_on_failure)
        with observe_span(
            self._tracer, "conversation.memory_observe", {"message_id": item.message_id}
        ):
            if not await self._observe(item, history, raise_on_failure=raise_on_failure):
                return
        if self._episodes is not None:
            try:
                with observe_span(
                    self._tracer,
                    "conversation.episode_observe",
                    {"message_id": item.message_id},
                ):
                    await self._episodes.observe(item, history=history_messages, now=observed_at)
            except Exception as exc:
                if raise_on_failure:
                    raise
                structlog.get_logger(__name__).warning(
                    "auto_reply.episode_observe_failed",
                    message_id=item.message_id,
                    error=str(exc),
                )
        with observe_span(
            self._tracer, "conversation.message_index", {"message_id": item.message_id}
        ):
            await self._index(item, raise_on_failure=raise_on_failure)
        if self._encounters is not None:
            # 接触时间线与回复解耦：它只回答"我见过谁"，失败不该影响已经发出去的回复。
            try:
                with observe_span(
                    self._tracer,
                    "conversation.encounter_observe",
                    {"message_id": item.message_id},
                ):
                    await self._encounters.observe(item)
            except Exception as exc:
                if raise_on_failure:
                    raise
                structlog.get_logger(__name__).warning(
                    "auto_reply.encounter_failed",
                    message_id=item.message_id,
                    error_type=type(exc).__name__,
                )
        if self._aliases is not None:
            # 别名学习也与回复解耦：它只影响"下次能不能认出这个称呼"。
            try:
                with observe_span(
                    self._tracer,
                    "conversation.alias_observe",
                    {"message_id": item.message_id},
                ):
                    await self._learn_aliases(item)
            except Exception as exc:
                if raise_on_failure:
                    raise
                structlog.get_logger(__name__).warning(
                    "auto_reply.alias_failed",
                    message_id=item.message_id,
                    error_type=type(exc).__name__,
                )
        if include_reflection:
            with observe_span(
                self._tracer, "conversation.reflect", {"message_id": item.message_id}
            ):
                await self._reflect(
                    item,
                    history_messages,
                    history,
                    raise_on_failure=raise_on_failure,
                )

    async def _learning_history(
        self, item: PendingMessage, messages: Sequence[HistoryMessage], rendered: str
    ) -> tuple[Sequence[HistoryMessage], str]:
        if self._learning_policy is None or not messages:
            return messages, rendered
        blocked = await self._learning_policy.blocked(
            conversation_id=item.conversation_id,
            message_ids=tuple(message.message_id for message in messages),
        )
        if not blocked:
            return messages, rendered
        safe = tuple(message for message in messages if message.message_id not in blocked)
        return safe, render_history(
            safe,
            agent_id=self._config.agent_channel_user_id,
            conjunction_members=item.conversation_kind is not ConversationKind.DIRECT,
            names=await self._speaker_names(item, safe),
        )

    async def _intercept_role_consent(self, item: PendingMessage) -> PersonalMemoryReply | None:
        command = (_text_of(item.content) or "").strip()
        if not is_role_consent(command) or self._role_consent is None:
            return None
        if item.conversation_kind is not ConversationKind.DIRECT:
            return PersonalMemoryReply("请在本人私聊管理角色关系。", action="memory_persona_role")
        enabled = command != PRIVATE_WITHDRAW
        binding_id = consent_binding_id(command)
        if enabled and binding_id is None:
            return PersonalMemoryReply(
                "请用 /relation accept 和创造者给你的绑定编号确认。",
                action="memory_persona_role",
            )
        changed = await self._role_consent.set_private_consent(
            SocialScope(
                tenant_id=item.tenant_id,
                channel_type=item.channel_type,
                channel_instance_id=item.channel_instance_id,
                agent_id=self._config.agent_channel_user_id,
                user_id=item.sender_channel_user_id,
                conversation_id=item.conversation_id,
                direct=True,
            ),
            item.message_id,
            allow=enabled,
            expected_binding_id=binding_id,
        )
        if changed:
            message = (
                "已允许在这段私聊中使用角色关系。" if enabled else "已撤销这段私聊的角色关系许可。"
            )
        else:
            message = "没有可更改的角色关系，或这条指令已经处理。"
        return PersonalMemoryReply(message, action="memory_persona_role")

    async def _handle_forced(
        self, item: PendingMessage, intercept: Any, *, scanned: int
    ) -> AutoReplyTick:
        """系统模板回复（遗忘确认等）：不调模型，但仍要写审计与 outbox。

        不写 ``chat_actions`` 就会让这条消息被反复重扫、反复问一遍——
        「那张表兼作决策标记」是这个桥接的前提。
        """
        forced = to_produce_command(
            item,
            config=self._config,
            forced_reply=intercept.reply,
            system_action_code=intercept.action,
            use_old_memory=not intercept.action.startswith("memory_"),
            allow_memory_learning=not intercept.action.startswith("memory_"),
        )
        forced_result = await self._produce.handle(forced)
        if isinstance(forced_result, Err):
            error = forced_result.error
            if error.retryable:
                return AutoReplyTick(scanned=scanned, message_id=item.message_id, error=error.code)
            failure_reason = (
                "admin_failed"
                if intercept.action.startswith("admin_")
                else (
                    f"commitment_failed:{error.code}"
                    if intercept.action.startswith("commitment_")
                    else f"forget_failed:{error.code}"
                )
            )
            await self._produce.abandon(forced, reason_code=failure_reason)
            return AutoReplyTick(
                scanned=scanned,
                message_id=item.message_id,
                replied=False,
                reason_code=failure_reason,
                covered=(item.message_id,),
            )
        return AutoReplyTick(
            scanned=scanned,
            message_id=item.message_id,
            replied=forced_result.value.sendable,
            reason_code=intercept.action,
            covered=(item.message_id,),
        )

    async def _decide_nudge(
        self, item: PendingMessage, *, now: datetime, scanned: int, budget_allowed: bool
    ) -> AutoReplyTick:
        if not _mentions(item.content, self._config.agent_channel_user_id):
            reason = "nudge_not_targeted"
        elif now - item.occurred_at > NUDGE_MAX_AGE:
            reason = "nudge_expired"
        elif self._nudge is None:
            reason = "nudge_disabled"
        else:
            return await self._handle_nudge(item, scanned=scanned, budget_allowed=budget_allowed)
        command = to_produce_command(item, config=self._config, nudged=True)
        await self._produce.abandon(command, reason_code=reason)
        return AutoReplyTick(
            scanned=scanned,
            message_id=item.message_id,
            reason_code=reason,
            covered=(item.message_id,),
        )

    async def _handle_nudge(
        self, item: PendingMessage, *, scanned: int, budget_allowed: bool = True
    ) -> AutoReplyTick:
        """Permission first; merge a quiet adjacent same-speaker burst before expression.

        ``THROTTLED`` 与 ``DAILY_CAP`` 是真沉默，但仍然要写 ``chat_actions``
        ——那张表兼作"这条消息决策过没有"的标记，漏写会让同一拍被反复处理
        并反复记账（额度会被自己吃光）。只有连续、已静默、同一发言人的文本
        才能并入；其他人的话和未形成完整轮次的文本继续独立处理。
        """
        nudge = self._nudge
        if nudge is None:  # pragma: no cover - 调用方已判空
            return AutoReplyTick(scanned=scanned, message_id=item.message_id)
        decision = await nudge.decide(
            agent_id=self._config.agent_channel_user_id,
            channel_user_id=item.sender_channel_user_id,
            conversation_id=item.conversation_id,
        )
        related_items: tuple[PendingMessage, ...] = ()
        overflow: tuple[str, ...] = ()
        if (
            decision.text
            and self._config.contextual_nudge_enabled
            and self._nudge_expression is not None
            and budget_allowed
        ):
            pending = await self._pending_snapshot()
            item_index = next(
                (
                    index
                    for index, candidate in enumerate(pending)
                    if candidate.message_id == item.message_id
                ),
                None,
            )
            if item_index is not None and item_index + 1 < len(pending):
                candidate = pending[item_index + 1]
                delta = (candidate.occurred_at - item.occurred_at).total_seconds()
                if (
                    candidate.conversation_id == item.conversation_id
                    and candidate.sender_channel_user_id == item.sender_channel_user_id
                    and not _is_nudge(candidate)
                    and 0 <= delta <= 120
                    and bool(semantic_text(_text_of(candidate.content) or ""))
                ):
                    turn = await self._resolve_turn(item)
                    merged = turn.items[1:]
                    if (
                        turn.head.message_id == item.message_id
                        and merged
                        and all(
                            candidate.conversation_id == item.conversation_id
                            and candidate.sender_channel_user_id == item.sender_channel_user_id
                            and not _is_nudge(candidate)
                            and bool(semantic_text(_text_of(candidate.content) or ""))
                            and not _mentions_other(
                                candidate.content, self._config.agent_channel_user_id
                            )
                            and not _quotes_other(
                                candidate.content, self._config.agent_channel_user_id
                            )
                            and group_control(_text_of(candidate.content)) is None
                            for candidate in merged
                        )
                    ):
                        related_items = merged
                        overflow = turn.dropped
        expression_text = decision.text
        transcript = ""
        if (
            expression_text
            and self._config.contextual_nudge_enabled
            and self._nudge_expression is not None
            and budget_allowed
        ):
            _, history_messages, _ = await self._load_history(item)
            if related_items:
                history_messages = (
                    *history_messages,
                    *(
                        HistoryMessage(
                            message_id=related.message_id,
                            sender_channel_user_id=related.sender_channel_user_id,
                            occurred_at=related.occurred_at,
                            content=related.content,
                        )
                        for related in related_items
                    ),
                )
            transcript = render_history(
                history_messages,
                agent_id=self._config.agent_channel_user_id,
                conjunction_members=item.conversation_kind is not ConversationKind.DIRECT,
                names=await self._speaker_names(item, history_messages),
            )
            expression = await self._nudge_expression.express(
                history=transcript,
                persona=self._config.persona,
                # 种子只影响兜底模板的选择：同一条拍一拍永远得到同一句，
                # 不同人的拍尽量不同（上一版两条拍一拍发出了逐字相同的句子）。
                seed=item.message_id,
                declined=decision.verdict is NudgeVerdict.DECLINE,
            )
            expression_text = expression.text
            structlog.get_logger(__name__).info(
                "nudge.expression", message_id=item.message_id, status=expression.status
            )
        command = to_produce_command(
            item,
            config=self._config,
            batch=related_items if decision.text else (),
            batch_text="\n".join(
                filter(None, (_text_of(related.content) for related in related_items))
            )
            if decision.text
            else "",
            overflow=overflow if decision.text else (),
            history=transcript if expression_text and self._config.contextual_nudge_enabled else "",
            forced_reply=expression_text,
            system_action_code=f"nudge_{decision.verdict.value}",
            channel_user_id=item.sender_channel_user_id,
            nudged=True,
        )
        if not decision.text:
            await self._produce.abandon(command, reason_code=f"nudge_{decision.verdict.value}")
            return AutoReplyTick(
                scanned=scanned,
                message_id=item.message_id,
                replied=False,
                reason_code=f"nudge_{decision.verdict.value}",
                covered=(
                    item.message_id,
                    *command.merged_message_ids,
                    *command.overflow_message_ids,
                ),
            )
        result = await self._produce.handle(command)
        if isinstance(result, Err):
            await self._produce.abandon(command, reason_code=f"nudge_failed:{result.error.code}")
            return AutoReplyTick(
                scanned=scanned,
                message_id=item.message_id,
                replied=False,
                reason_code=f"nudge_failed:{result.error.code}",
                covered=(
                    item.message_id,
                    *command.merged_message_ids,
                    *command.overflow_message_ids,
                ),
            )
        return AutoReplyTick(
            scanned=scanned,
            message_id=item.message_id,
            replied=result.value.sendable,
            reason_code=f"nudge_{decision.verdict.value}",
            covered=(
                item.message_id,
                *command.merged_message_ids,
                *command.overflow_message_ids,
            ),
        )

    async def _reflect(
        self,
        item: PendingMessage,
        history_messages: Sequence[HistoryMessage],
        history: str,
        *,
        raise_on_failure: bool = False,
    ) -> None:
        """反思**按人跨会话**累积（第二阶段）。

        以前只在私聊跑，理由是"群聊里一段记录有七八个人，从混在一起的文本里
        总结'这个人'必然张冠李戴"。现在输入改成"这个人跨所有会话的发言"
        （``ReflectionRunner`` 里的 ``PersonMessageQuery``），噪音问题自然消失，
        而且满足"在 A 群认识的人，B 群和私聊都该记得"。

        **注入仍然只在私聊**（见 ``MindService.load(include_reflections=...)``）：
        反思是对一个人的私密判断，在群里说出来就是泄露。
        """
        if self._config.memory_corrections_enabled:
            # 理由码必须说实话。原来这里写的是 ``source_provenance_unavailable``，
            # 于是一天 366 条日志全在指"来源不可用"，而实际上一条反思都没跑过
            # （``agent_reflections`` 全表 0 行）——排查方向被这个码带偏了整整一天。
            # 真实情况：W6-R2 拆记忆来源线时把这条路径先关了，**没有恢复条件**。
            structlog.get_logger(__name__).info(
                "auto_reply.reflection_skipped",
                message_id=item.message_id,
                reason_code="disabled_by_memory_corrections",
            )
            return
        if self._reflection is None:
            return
        await self._reflection.run(
            tenant_id=item.tenant_id,
            conversation_id=item.conversation_id,
            channel_type=item.channel_type,
            channel_instance_id=item.channel_instance_id,
            channel_user_id=item.sender_channel_user_id,
            agent_id=self._config.agent_channel_user_id,
            recent=history_messages,
            transcript=history,
            raise_on_failure=raise_on_failure,
        )

    async def _resolve_turn(self, head: PendingMessage) -> PendingTurn:
        """等这个会话安静下来，再重查一次，把这一批收成一个轮次（W5）。

        **为什么必须在等之后才取快照**：等待期间新消息还在进来。等之前取快照，
        最后那几秒进的话会漏掉，而漏掉的那句下一轮会变成一条独立回复——
        正是要消除的模式。

        **为什么单条消息也要等**：第一版只在"已经看到第二句"时才等，结果
        对方按 3~6 秒节奏连发三句时，第一句在我们决定时还是孤零零的一条，
        于是被单独回了，后面两条又各自成批。**半合并比不合并更难理解**——
        用户看到的是"有时候合并、有时候不合并"。所以窗口是无条件的：
        最后一条安静满 ``merge_quiet_seconds`` 才开口。

        等待有界：最多重查 ``_MERGE_MAX_ROUNDS`` 轮，且总时长不超过
        ``merge_max_wait_seconds``。无界循环会让一个刷屏的会话卡住整个 worker，
        而且单测里的 FixedClock 不前进会直接挂死。
        """
        turn = self._select_turn(await self._pending_snapshot(), head)
        if self._config.merge_quiet_seconds <= 0:
            # 0 = 关闭聚合（总开关）。运维要"每条消息单独回"时只改这一个值，
            # 不用同时去动 merge_max_messages。
            return PendingTurn(items=(head,))

        deadline = self._clock.now() + timedelta(seconds=self._config.merge_max_wait_seconds)
        for _ in range(_MERGE_MAX_ROUNDS):
            now = self._clock.now()
            quiet = self._config.merge_quiet_seconds
            if self._short_voice_turn(turn):
                quiet = min(quiet, VOICE_REQUEST_QUIET_SECONDS)
            image_turn = self._config.vision_enabled and any(
                image_refs(item.content) for item in turn.items
            )
            if (_has_non_text(turn.items) and not image_turn) or now >= deadline:
                break
            tail_age = (now - turn.tail.occurred_at).total_seconds()
            if tail_age >= quiet:
                break
            # **别人还在说就不必等**：合并只发生在同一发言人之间（定向补充与
            # 兴趣连发两条路径都是），别人说话时等下去一秒都合不进来。
            # 2026-11-20 实测：忙碌群里 tail 永远不安静，每个决策都等到
            # ``merge_max_wait`` 上限（20 秒），把后面 @ 她的消息压到 4~9 分钟
            # 之后才轮到——那次事故的主因是"每件事都占 lane 11 秒"，不是
            # "她想回太多"。等"这一批说完"从来就该是等**这个人**说完。
            if self._same_speaker_stopped(await self._pending_snapshot(), head, turn):
                break
            wait = min(quiet - tail_age, (deadline - now).total_seconds())
            if wait <= 0:
                break
            await self._sleep(wait)
            turn = self._select_turn(await self._pending_snapshot(), head)
        return turn

    def _short_voice_turn(self, turn: PendingTurn) -> bool:
        return (
            self._config.voice_fast_reply_enabled
            and len(turn.items) == 1
            and not turn.dropped
            and is_short_voice_request(
                turn.tail.content,
                channel_type=turn.tail.channel_type,
                kind=turn.tail.conversation_kind,
                agent_id=self._config.agent_channel_user_id,
                agent_display_name=self._config.agent_display_name,
            )
        )

    def _same_speaker_stopped(
        self,
        pending: Sequence[PendingMessage],
        head: PendingMessage,
        turn: PendingTurn,
    ) -> bool:
        """同会话里在 ``turn.tail`` 之后发言的全是**别人** → 这条发言人的批次已结束。

        没人再说话时返回 ``False``：对方可能正在打字，那正该继续等。
        """
        tail_at = turn.tail.occurred_at
        newer = [
            item
            for item in pending
            if item.conversation_id == head.conversation_id and item.occurred_at > tail_at
        ]
        if not newer:
            return False
        return all(item.sender_channel_user_id != head.sender_channel_user_id for item in newer)

    async def _log_reconcile_shadow(
        self,
        head: PendingMessage,
        turn: PendingTurn,
        *,
        now: datetime,
    ) -> None:
        """影子模式：只记录"按会话级合并会怎么选"，**不改任何实际行为**。

        要回答的两个问题，切真跑前必须都是 0：

        * 新规则会不会漏掉硬指向消息（``would_supersede_directed``）；
        * 它与当前实际选择差多少（``same_target`` / ``superseded``）。

        多一次 ``_pending_snapshot()`` 是无害的：它按 ``(conversation_id, occurred_at)``
        走索引，且读的正是下一秒要做决策的同一批行。
        """
        try:
            snapshot = await self._pending_snapshot()
        except Exception as exc:  # 影子是观测，永远不该影响主流程
            structlog.get_logger(__name__).warning(
                "reply.reconcile_shadow_failed",
                conversation_id=head.conversation_id,
                error_type=type(exc).__name__,
            )
            return

        candidates = tuple(
            TurnCandidate(
                message_id=item.message_id,
                sender_id=item.sender_channel_user_id,
                occurred_at=item.occurred_at,
                directed=_is_directed(item, self._config.agent_channel_user_id),
                channel_sequence=item.channel_sequence,
            )
            for item in snapshot
            if item.conversation_id == head.conversation_id
        )
        plan = plan_turn(
            candidates,
            at=now,
            max_batch=self._config.merge_max_messages,
        )
        superseded = set(plan.supersede_ids)
        superseded_directed = sum(
            1 for item in candidates if item.directed and item.message_id in superseded
        )
        structlog.get_logger(__name__).info(
            "reply.reconcile_shadow",
            conversation_id=head.conversation_id,
            actual_target=turn.tail.message_id,
            plan_reason=plan.reason.value,
            plan_target=plan.target_message_id or "",
            same_target=plan.target_message_id == turn.tail.message_id,
            candidates=len(candidates),
            superseded=len(superseded),
            superseded_directed=superseded_directed,
            would_supersede_actual=turn.tail.message_id in superseded,
            actual_target_age_seconds=round((now - turn.tail.occurred_at).total_seconds(), 1),
            plan_target_age_seconds=plan.details.get("target_age_seconds", ""),
        )

    def _select_turn(self, pending: Sequence[PendingMessage], head: PendingMessage) -> PendingTurn:
        if self._config.group_controls_enabled and head.conversation_kind is ConversationKind.GROUP:
            if group_control(_text_of(head.content)) is not None:
                return PendingTurn(items=(head,))
            before_control: list[PendingMessage] = []
            for item in pending:
                if (
                    item.conversation_id == head.conversation_id
                    and group_control(_text_of(item.content)) is not None
                ):
                    break
                before_control.append(item)
            pending = before_control
        if self._admin_gate is not None and head.conversation_kind is ConversationKind.DIRECT:
            if AccessAdminGate.is_command_boundary(_text_of(head.content) or ""):
                return PendingTurn(items=(head,))
            before_command: list[PendingMessage] = []
            for item in pending:
                if (
                    item.conversation_id == head.conversation_id
                    and AccessAdminGate.is_command_boundary(_text_of(item.content) or "")
                ):
                    break
                before_command.append(item)
            pending = before_command
        if self._role_consent is not None:
            before_consent: list[PendingMessage] = []
            for item in pending:
                if item.conversation_id == head.conversation_id and is_role_consent(
                    _text_of(item.content) or ""
                ):
                    break
                before_consent.append(item)
            pending = before_consent
        if self._uses_interest_burst(head):
            return select_interest_burst(
                pending,
                head=head,
                agent_id=self._config.agent_channel_user_id,
                max_messages=self._config.merge_max_messages,
                quiet_seconds=self._config.merge_quiet_seconds,
            )
        return select_turn(
            pending,
            head=head,
            agent_id=self._config.agent_channel_user_id,
            max_messages=self._config.merge_max_messages,
            quiet_seconds=self._config.merge_quiet_seconds,
        )

    def _uses_interest_burst(self, item: PendingMessage) -> bool:
        return (
            self._config.interest_open
            and self._preferences is not None
            and self._preferences.config.enabled
            and item.conversation_kind is ConversationKind.GROUP
            and not _is_directed(item, self._config.agent_channel_user_id)
            and not _mentions_other(item.content, self._config.agent_channel_user_id)
            and not _quotes_other(
                item.content, self._config.agent_channel_user_id, item.sender_channel_user_id
            )
            and bool(_text_of(item.content))
        )

    async def _covered_by_turn(self, item: PendingMessage) -> bool:
        """这条消息在她上一次开口**之前**就已经到了吗？

        是的话它属于已经被回答过的那一轮，不再单独开一轮决策。这不是加一条过滤
        规则，而是把"轮"补成系统里的一等概念：**她发言即关闭一轮**，轮内到达的
        消息（包括她在打字期间进来的）只作为背景进下一轮的历史。

        2026-11-23 实测的成因：消息 21:49:13 到达，她 21:49:20 才说完；系统按
        "这条消息还没有 ``chat_actions``" 又给它开了一轮，于是同一个话题她连回
        两条、看起来很多余。逐条看那两条都"有理由"，所以按消息类型打补丁永远
        修不干净——问题在于"一条刺激被算了两次"。

        **只管群聊**：私聊里每条消息都是对她说的，"她刚说完就当没看见"
        是另一个方向的 bug（用户看到的是"我问了它不回"）。

        **定向消息不受水位限制**：@ 她、引用她一律照常处理。被点名必须回。

        **回看有上界**（``TURN_COVER_WINDOW``）：只覆盖"她在打字期间"进来的那批。
        没有这个上界，一次积压之后她回一条就会把几十分钟的群消息全判成已回答。
        """
        if item.conversation_kind is not ConversationKind.GROUP:
            return False
        if self._send_ledger is None:
            return False
        if _is_directed(item, self._config.agent_channel_user_id):
            return False
        try:
            spoken_at = await self._send_ledger.last_agent_speech_at(
                conversation_id=item.conversation_id
            )
        except Exception as exc:  # pragma: no cover - 仓储异常兜底
            # 读不到水位就当没有水位：把一条没被回答的消息判成"回答过了"，
            # 比多回一条糟糕得多，而且用户完全无从察觉。
            structlog.get_logger(__name__).warning(
                "auto_reply.turn_watermark_failed",
                conversation_id=item.conversation_id,
                error=str(exc),
            )
            return False
        return (
            spoken_at is not None
            and item.occurred_at <= spoken_at
            and spoken_at - item.occurred_at <= TURN_COVER_WINDOW
        )

    async def _pending_snapshot(self) -> Sequence[PendingMessage]:
        """重查待处理队列。

        条数取 ``merge_max_messages * 2``（至少 ``batch_limit``）：
        ``batch_limit`` 默认为 1（历史原因：一次只决定一条），只用它取不到第二句，
        聚合会永远退化。

        为什么要 **2 倍**：超出单批上限的消息也得"看得见"才写得进
        ``merged_overflow``——看不见就只能等下轮把它们当新消息各回一条，
        绕回"连着答采访"。一倍留给这一批，一倍留给被挤掉的。
        """
        now = self._clock.now()
        limit = max(self._config.batch_limit, self._config.merge_max_messages * 2)
        return await self._source.find_pending(
            since=now - timedelta(seconds=self._config.lookback_seconds),
            exclude_sender=self._config.agent_channel_user_id,
            limit=limit,
        )

    async def _intercept_forget(self, item: PendingMessage):  # type: ignore[no-untyped-def]
        """问遗忘门这条消息是不是「忘掉我的某某」。

        返回 ``None`` 表示与遗忘无关。门**约定不抛异常**，这里仍兜一层：
        门坏了最多是"这句话没被当成遗忘请求"，不该让消息卡在 pending。
        """
        control = self._memory_control(item)
        if self._forget_gate is None or control.stop_read or control.stop_write:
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

    async def _intercept_commitment(self, item: PendingMessage):  # type: ignore[no-untyped-def]
        text = _text_of(item.content)
        if not text:
            return None
        if not any(
            cue in text
            for cue in (
                "记住",
                "记一下",
                "记着",
                "帮我记",
                "谁欠",
                "谁答应",
                "谁请",
                "有哪些承诺",
                "记了哪些",
                "结清",
                "完成承诺",
                "标记承诺完成",
                "确认",
                "确定",
                "取消",
                "不用",
                "算了",
            )
        ):
            return None
        if self._commitments is None:
            return _CommitmentFailureIntercept(
                reply="承诺记忆服务暂不可用，这次没有记录。",
                action="commitment_unavailable",
            )
        try:
            return await self._commitments.intercept(
                tenant_id=item.tenant_id,
                workspace_id=item.workspace_id,
                channel_type=item.channel_type,
                channel_instance_id=item.channel_instance_id,
                channel_user_id=item.sender_channel_user_id,
                conversation_id=item.conversation_id,
                source_message_id=item.message_id,
                text=text,
                at=item.occurred_at,
            )
        except Exception as exc:  # pragma: no cover - operational failures are surfaced
            structlog.get_logger(__name__).exception(
                "auto_reply.commitment_gate_failed",
                message_id=item.message_id,
                error=str(exc),
            )
            return _CommitmentFailureIntercept(
                reply="承诺记忆暂时不可用，这次没有记录。请稍后再试。",
                action="commitment_failed",
            )

    async def _describe_commitments(self, item: PendingMessage) -> str:
        if self._commitments is None:
            return ""
        try:
            return await self._commitments.describe(
                tenant_id=item.tenant_id,
                conversation_id=item.conversation_id,
                channel_user_id=item.sender_channel_user_id,
            )
        except Exception as exc:  # pragma: no cover - read failure does not alter source facts
            structlog.get_logger(__name__).warning(
                "auto_reply.commitment_describe_failed",
                conversation_id=item.conversation_id,
                error=str(exc),
            )
            return ""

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

    async def _load_history(
        self, item: PendingMessage, *, cursor_message: PendingMessage | None = None
    ) -> tuple[str, tuple[HistoryMessage, ...], dict[str, str]]:
        """装配「最近对话」。失败只降级为空历史，不阻断回复。

        历史是增强项：查不到最多是"答得笨一点"，而抛异常会让这条消息
        一直停在 pending 反复重试，比答得笨糟得多。

        同时把消息对象带出去：证据池要用它们的内容，语义召回要排除它们的 id。
        再查一次既多一次往返，也会让两次快照可能不一致。

        第三个返回值是 ``渠道用户 → 显示名``。它也要带出去：稍后过滤/重渲染
        历史（纠正、证据）以及「本轮谁在说」都要用同一份名字，各查一次
        既多开销也可能拿到不一致的名字。

        ``cursor_message`` 是「历史上界」。消息聚合时必须传**批首**：
        传批尾的话，同批的其他几条会先作为历史出现一遍，又在「本轮要求」里
        再出现一遍——模型看到同一句话说两次，会当成对方重复强调。
        """
        if self._config.history_limit <= 0:
            return "", (), {}
        try:
            messages = await self._eligible_echoes(
                item,
                await self._history.recent_messages(
                    conversation_id=item.conversation_id,
                    cursor=HistoryCursor.of(cursor_message or item),
                    limit=self._config.history_limit,
                ),
            )
        except Exception as exc:
            structlog.get_logger(__name__).warning(
                "auto_reply.history_failed", conversation_id=item.conversation_id, error=str(exc)
            )
            return "", (), {}
        names = await self._speaker_names(item, messages)
        return (
            render_history(
                messages,
                agent_id=self._config.agent_channel_user_id,
                # 群聊里可能有多个发言人，全员标"对方"会让模型混人。
                conjunction_members=item.conversation_kind is not ConversationKind.DIRECT,
                names=names,
            ),
            messages,
            names,
        )

    async def _mention_candidates(
        self, item: PendingMessage, speaker_names: dict[str, str]
    ) -> tuple[tuple[str, str], ...]:
        """这一轮可以真 @ 谁：``(显示名, channel_user_id)``，最多 ``_MENTION_CANDIDATES``。

        取两段的并集：

        * 本次历史里的发言人（``speaker_names`` 已经有名字，零额外查询）；
        * **这个会话近 30 天说过话的人**（``recent_speakers``）——"认得"不等于
          "刚说过话"，只取第一段会让"把 X 叫出来"永远失败在一个刚没说话的人身上。

        名字取不到的人剔除：@ 人必须有一个能在弹层里被认出来的名字，
        没有名字的人放进去只会让模型挑到一个必然失败的选项。
        """
        names: dict[str, str] = {
            sender_id: name
            for sender_id, name in speaker_names.items()
            if name and sender_id != self._config.agent_channel_user_id
        }
        history = getattr(self._history, "recent_speakers", None)
        if callable(history) and self._display_names is not None:
            try:
                speakers = await history(
                    conversation_id=item.conversation_id,
                    since=item.occurred_at - _MENTION_LOOKBACK,
                    limit=_MENTION_CANDIDATES,
                )
            except Exception as exc:  # 查询失败只是候选变少，不该影响回复
                structlog.get_logger(__name__).warning(
                    "auto_reply.recent_speakers_failed", error_type=type(exc).__name__
                )
                speakers = ()
            missing = [
                sender_id
                for sender_id in speakers
                if sender_id
                and sender_id != self._config.agent_channel_user_id
                and sender_id not in names
            ]
            if missing:
                try:
                    extra = await self._display_names.names(
                        tenant_id=item.tenant_id,
                        channel_instance_id=item.channel_instance_id,
                        channel_user_ids=tuple(missing),
                    )
                except Exception as exc:
                    structlog.get_logger(__name__).warning(
                        "auto_reply.recent_speaker_names_failed",
                        error_type=type(exc).__name__,
                    )
                    extra = {}
                for sender_id, name in extra.items():
                    if name and sender_id != self._config.agent_channel_user_id:
                        names[sender_id] = name
        return tuple((name, sender_id) for sender_id, name in names.items())[:_MENTION_CANDIDATES]

    async def _speaker_names(
        self, item: PendingMessage, messages: Sequence[HistoryMessage]
    ) -> dict[str, str]:
        """这批发言人的显示名。查不到就是空字典——回复路径不受影响。"""
        if self._display_names is None or item.conversation_kind is ConversationKind.DIRECT:
            return {}
        sender_ids = tuple(dict.fromkeys(message.sender_channel_user_id for message in messages))
        if not sender_ids:
            return {}
        try:
            return dict(
                await self._display_names.names(
                    tenant_id=item.tenant_id,
                    channel_instance_id=item.channel_instance_id,
                    channel_user_ids=sender_ids,
                )
            )
        except Exception as exc:
            structlog.get_logger(__name__).warning(
                "auto_reply.display_names_failed", error_type=type(exc).__name__
            )
            return {}

    async def _eligible_echoes[Hit: (HistoryMessage, RecalledMessage)](
        self, item: PendingMessage, hits: Sequence[Hit]
    ) -> tuple[Hit, ...]:
        privacy = self._config.memory_privacy_controls_enabled
        if not (privacy or self._config.memory_corrections_enabled):
            return tuple(hits)
        agent_id = self._config.agent_channel_user_id
        origins: dict[str, str] = {}
        if privacy and self._learning_policy is not None:
            source_ids = {
                message_id
                for hit in hits
                if hit.sender_channel_user_id == agent_id
                for message_id in hit.source_message_ids
            }
            if source_ids:
                origins = await self._learning_policy.source_conversations(
                    item.tenant_id, item.channel_type, item.channel_instance_id, tuple(source_ids)
                )
        # Cross-conversation content may have been shared under a grant that has since expired.
        # Read it again via the typed record and its current policy instead of a previous reply.
        return tuple(
            hit
            for hit in hits
            if hit.sender_channel_user_id != agent_id
            or (
                hit.source_message_ids
                and (
                    not privacy
                    or all(
                        origins.get(src) == item.conversation_id for src in hit.source_message_ids
                    )
                )
            )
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
            hits = await self._eligible_echoes(item, found)
        except Exception as exc:  # pragma: no cover - Port 约定不抛，兜底
            structlog.get_logger(__name__).warning("auto_reply.recall_failed", error=str(exc))
            return "", ()
        cross = await self._recall_across(item, query=query, history_ids=history_ids)
        if cross:
            hits = (*cross, *hits)
        return render_recalled(hits, agent_id=self._config.agent_channel_user_id), hits

    async def _recall_across(
        self, item: PendingMessage, *, query: str, history_ids: tuple[str, ...]
    ) -> tuple[RecalledMessage, ...]:
        """跨会话召回他自己说过的话（C3）。

        **开启跨会话记忆后，还须满足以下条件**：
        1. 私聊——群里不跨（R1）；
        2. 这句话在问"别处发生过什么"（``scope_for`` 的规则触发，不是每轮都查）；
        3. 仓储实现了 ``recall_across``——旧替身没有这个方法时按"没有"处理，
           不能因为增强项缺失就不回消息。
        """
        if not self._config.cross_session_memory_enabled or self._recall is None:
            return ()
        if item.conversation_kind is not ConversationKind.DIRECT:
            return ()
        scope = scope_for(query, direct=True)
        if scope is not RecallScope.SAME_PERSON:
            return ()
        across = getattr(self._recall, "recall_across", None)
        if across is None:  # pragma: no cover - 旧替身
            return ()
        try:
            found = await across(
                tenant_id=item.tenant_id,
                conversation_id=item.conversation_id,
                query=query,
                sender=item.sender_channel_user_id,
                exclude_message_ids=(*history_ids, item.message_id),
                limit=self._config.cross_session_limit,
            )
        except Exception as exc:  # pragma: no cover - Port 约定不抛，兜底
            structlog.get_logger(__name__).warning(
                "auto_reply.recall_across_failed", error_type=type(exc).__name__
            )
            return ()
        return tuple(found)

    async def _evidence_pool(
        self,
        item: PendingMessage,
        *,
        current_messages: tuple[PendingMessage, ...],
        history_messages: tuple[HistoryMessage, ...],
        recalled_hits: tuple[RecalledMessage, ...],
        include_memory: bool = True,
        profile_evidence: tuple[EvidenceItem, ...] = (),
    ) -> tuple[EvidenceItem, ...]:
        """构造本轮证据池：只有**真的喂给过模型**的材料才进池。

        为什么不把整个会话的历史都放进去：池是"模型可以说'我依据这个'"的白名单，
        放进没喂过的材料等于允许它引用看不见的东西——那和没有核验是一回事。

        事实那一段统一走 ``PersonDirectory.facts_of``：**被问到的第三方也算**
        证据来源。原先只取发送者本人的事实，于是"羊驼是谁"这类问题的答案
        （属于羊驼、不属于提问者）永远没有证据可用——门禁判它无据 → 整条删光
        → 发一句系统话术（2026-11-25 实测 09:12/09:13 连续两次）。
        """
        pool: list[EvidenceItem] = []
        seen: set[str] = set()

        for current in current_messages:
            ref = f"msg:{current.message_id}"
            if ref not in seen:
                seen.add(ref)
                pool.append(EvidenceItem(ref=ref, text=_render_parts(current.content)))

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

        for evidence in profile_evidence:
            if evidence.ref not in seen:
                seen.add(evidence.ref)
                pool.append(evidence)

        if include_memory and self._memory is not None:
            for channel_user_id in await self._evidence_targets(item):
                try:
                    person = await self._person_directory().facts_of(
                        tenant_id=item.tenant_id,
                        channel_type=item.channel_type,
                        channel_instance_id=item.channel_instance_id,
                        channel_user_id=channel_user_id,
                        at=item.occurred_at,
                        include_sensitive=(
                            item.conversation_kind is ConversationKind.DIRECT
                            and channel_user_id == item.sender_channel_user_id
                        ),
                    )
                except Exception as exc:  # pragma: no cover - Port 约定不抛
                    structlog.get_logger(__name__).warning(
                        "auto_reply.evidence_memory_failed", error=str(exc)
                    )
                    continue
                for ref, text in person.fact_items:
                    if ref not in seen:
                        seen.add(ref)
                        pool.append(EvidenceItem(ref=ref, text=text))

        return tuple(pool)

    async def _evidence_targets(self, item: PendingMessage) -> tuple[str, ...]:
        """证据池要覆盖的人：发言者本人 + 这句话里被提到的别人（最多 2 个）。

        上限 2 与 ``_describe_named_people`` 一致：喂给模型多少人的资料，
        证据池就覆盖多少人。多了既挤上下文，也让核验器难以对齐。
        """
        targets = [item.sender_channel_user_id]
        if self._named_people is not None:
            text = _text_of(item.content)
            if text:
                try:
                    named = await self._person_directory().named_in(
                        tenant_id=item.tenant_id,
                        channel_type=item.channel_type,
                        channel_instance_id=item.channel_instance_id,
                        conversation_id=item.conversation_id,
                        text=text,
                        at=item.occurred_at,
                        any_conversation=self._config.cross_session_memory_enabled
                        and item.conversation_kind is ConversationKind.DIRECT,
                        include_sensitive=False,
                    )
                except Exception as exc:  # pragma: no cover - 只读查询兜底
                    structlog.get_logger(__name__).warning(
                        "auto_reply.evidence_named_people_failed",
                        error_type=type(exc).__name__,
                    )
                    named = ()
                for person in named:
                    if person.channel_user_id not in targets:
                        targets.append(person.channel_user_id)
        return tuple(targets)

    async def _index(self, item: PendingMessage, *, raise_on_failure: bool = False) -> None:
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
                raise_on_failure=raise_on_failure,
            )
        except EmbeddingCallError as exc:
            # 消息已经持久化。向量服务失败时继续完成认人和观察，避免挡住后续回复。
            structlog.get_logger(__name__).warning(
                "auto_reply.index_provider_unavailable",
                message_id=item.message_id,
                status=exc.status,
                retryable=exc.retryable,
            )
        except Exception as exc:  # pragma: no cover - Port 约定不抛，兜底
            if raise_on_failure:
                raise
            structlog.get_logger(__name__).warning("auto_reply.index_failed", error=str(exc))

    async def _describe_memory(self, item: PendingMessage) -> str:
        """取「关于这个人的已知信息」。失败降级为空串。

        **群聊只灌能公开的那几类事实**（B 方案）：关于这个人的事实按
        ``channel_user_id`` 存、跨群跨私聊共享，所以"她在私聊里知道的"
        默认会流到群里。``include_sensitive`` 是唯一的闸门，见
        ``knowledge.GROUP_VISIBLE_PREDICATES``。

        **除了发言人，还会按名字补上"被提到的那个人"**（P7-R4）。
        真实事故：用户在群里介绍过「以后叫他洋哥 @李孬蛋」，隔天问「洋哥是谁」
        她答不出来——因为画像只按发言人取，而那一轮发言的不是洋哥。
        现在只要这句话里出现了本会话记录过的称呼，就把那个人的画像一起带上。
        """
        if self._memory is None:
            return ""
        try:
            own = await self._memory.describe(
                tenant_id=item.tenant_id,
                channel_type=item.channel_type,
                channel_instance_id=item.channel_instance_id,
                channel_user_id=item.sender_channel_user_id,
                seen_at=item.occurred_at,
                include_sensitive=item.conversation_kind is ConversationKind.DIRECT,
            )
        except Exception as exc:  # pragma: no cover - Port 约定不抛，兜底
            structlog.get_logger(__name__).warning(
                "auto_reply.memory_describe_failed", error=str(exc)
            )
            return ""
        return "\n".join(part for part in (own, await self._describe_named_people(item)) if part)

    async def _authorized_profile(
        self, item: PendingMessage, *, speaker_names: Mapping[str, str]
    ) -> tuple[str, tuple[EvidenceItem, ...], tuple[str, ...]]:
        sender = item.sender_channel_user_id
        audience = FactAudience(
            conversation_id=item.conversation_id,
            requester_channel_user_id=sender,
            direct=item.conversation_kind is ConversationKind.DIRECT,
            cross_session_enabled=self._config.cross_session_memory_enabled,
        )
        names = {sender: "发言者"}
        if self._named_people is not None:
            try:
                named = await self._person_directory().named_in(
                    tenant_id=item.tenant_id,
                    channel_type=item.channel_type,
                    channel_instance_id=item.channel_instance_id,
                    conversation_id=item.conversation_id,
                    text=_text_of(item.content) or "",
                    at=item.occurred_at,
                    with_facts=False,
                )
                names.update({person.channel_user_id: person.name for person in named})
            except Exception as exc:
                structlog.get_logger(__name__).warning(
                    "auto_reply.profile_names_failed", error_type=type(exc).__name__
                )
        blocks: list[str] = []
        evidence: list[EvidenceItem] = []
        sources: set[str] = set()
        name_counts = Counter(names.values())
        for user_id, name in names.items():
            if user_id != sender:
                if name_counts[name] > 1:
                    notice = f"「{name}」这个称呼对应多人，需要确认是哪一位。"
                    if notice not in blocks:
                        blocks.append(notice)
                    continue
                display_name = speaker_names.get(user_id, "")
                identity = f"【{name}】是已有记录的称呼。"
                if display_name and display_name != name:
                    identity += f"对应这段聊天记录里的「{display_name}」。"
                blocks.append(identity)
            if self._memory is None:
                continue
            try:
                facts = await self._memory.facts_for(
                    tenant_id=item.tenant_id,
                    channel_type=item.channel_type,
                    channel_instance_id=item.channel_instance_id,
                    channel_user_id=user_id,
                    seen_at=item.occurred_at,
                    audience=audience,
                )
            except Exception as exc:
                structlog.get_logger(__name__).warning(
                    "auto_reply.authorized_profile_failed", error_type=type(exc).__name__
                )
                continue
            if user_id == sender and facts:
                blocks.append(f"【{name}】")
            for fact in facts:
                subject = f"{fact.scope} · {fact.label}" if fact.scope else fact.label
                value = f"{subject}：{fact.value}"
                blocks.append(f"- {value}")
                evidence.append(EvidenceItem(ref=f"fact:{fact.fact_id}", text=value))
                sources.add(fact.source_message_id)
        return "\n".join(blocks), tuple(evidence), tuple(sorted(sources - {""}))

    async def _world_memory(self, item: PendingMessage) -> str:
        """「最近认识谁」——跨会话的熟人册（C1）。

        **只在私聊、且这句话在问人时**才查库：
        群里问"群里有什么新朋友"要答的是**这个群**，答案已经在最近对话里了，
        把别的群的名单搬过去就是 R1 红线；而每轮都查一次是纯浪费。

        失败降级为空串：跨会话回忆是增强项，读不到不该让她不回消息。
        """
        if not self._config.cross_session_memory_enabled or self._encounters is None:
            return ""
        text = _text_of(item.content)
        scope = scope_for(text, direct=item.conversation_kind is ConversationKind.DIRECT)
        if scope is not RecallScope.AGENT_WORLD:
            return ""
        try:
            found = await self._person_directory().recent(
                tenant_id=item.tenant_id,
                channel_type=item.channel_type,
                channel_instance_id=item.channel_instance_id,
                at=item.occurred_at,
                days=self._config.cross_session_days,
                limit=self._config.cross_session_limit,
                include_sensitive=False,
            )
        except Exception as exc:
            structlog.get_logger(__name__).warning(
                "auto_reply.world_memory_failed", error_type=type(exc).__name__
            )
            return ""
        return render_roster(found)

    async def _learn_aliases(self, item: PendingMessage) -> None:
        """把"这位就是松洋师傅，你可以叫他孬蛋"这类介绍动作落成别名。

        只能绑到本条消息 ``@`` 到的人身上——不猜。没有 ``@`` 就只有"他"，
        而"他"在群里可以指任何人，绑错会一直错下去。

        **自报（我是X / 叫我X）绑到说话人自己**：这一路以前完全不存在，
        而真机上的介绍多是这个形状（「我是松洋，你也可以叫我孬蛋」），
        于是 `person_aliases` 建表以来一条都没写进去过。
        """
        store = self._aliases
        if store is None:
            return
        text = _text_of(item.content) or ""
        await self._bind_aliases(
            item, store, self_aliases(text), channel_user_id=item.sender_channel_user_id
        )
        introduced = introduced_aliases(text)
        if introduced:
            for channel_user_id in _mention_ids(item.content, self._config.agent_channel_user_id):
                await self._bind_aliases(item, store, introduced, channel_user_id=channel_user_id)
        # 两条别名互指（"X 就是 Y"）：两边都能解析到人才绑。
        for left, right in equivalent_pairs(text):
            left_ids = await store.resolve(
                tenant_id=item.tenant_id,
                channel_instance_id=item.channel_instance_id,
                alias=left,
            )
            right_ids = await store.resolve(
                tenant_id=item.tenant_id,
                channel_instance_id=item.channel_instance_id,
                alias=right,
            )
            for channel_user_id in (*left_ids, *right_ids):
                await self._bind_aliases(
                    item, store, (left, right), channel_user_id=channel_user_id
                )

    async def _bind_aliases(
        self,
        item: PendingMessage,
        store: PersonAliasStore,
        aliases: Sequence[str],
        *,
        channel_user_id: str,
    ) -> None:
        if not aliases or not channel_user_id:
            return
        await store.bind(
            tenant_id=item.tenant_id,
            channel_instance_id=item.channel_instance_id,
            aliases=aliases,
            channel_user_id=channel_user_id,
            source_message_id=item.message_id,
            at=item.occurred_at,
        )

    async def _learn_knowledge(self, items: Sequence[PendingMessage], *, now: datetime) -> None:
        """把「教她的话」记下来。

        **整批一起看**，而不是逐条独立判定：真机上用户是分三条教的——
        先贴正文，再发「这段记好了」，再补一句「是仙尊励志的语录」。
        逐条看三条都不算教学，于是正文一条都没进库（22:00 就是这么丢的）。

        为什么在生成之前做：教她的那条消息本身就该被回答成"我记住了"。
        """
        if self._knowledge is None or not items:
            return
        head = items[0]
        batch: list[tuple[str, str, str]] = []
        quoted_message_ids: dict[str, str] = {}
        for message in items:
            if message.sender_channel_user_id != head.sender_channel_user_id:
                continue
            quoted = ""
            parts = message.content.get("parts")
            if isinstance(parts, list):
                quotes = [
                    part for part in parts if isinstance(part, dict) and part.get("type") == "quote"
                ]
                if len(quotes) == 1:
                    quote = quotes[0]
                    source_id = quote.get("quoted_message_id")
                    sender = quote.get("quoted_sender_id")
                    if sender == message.sender_channel_user_id or (
                        sender is None and isinstance(source_id, str) and source_id
                    ):
                        quoted = next(iter(_quoted_texts(message.content)), "")
                        if isinstance(source_id, str) and source_id:
                            quoted_message_ids[message.message_id] = source_id
            batch.append((message.message_id, _text_of(message.content) or "", quoted))
        try:
            await self._knowledge.learn_batch(
                tenant_id=head.tenant_id,
                channel_type=head.channel_type,
                channel_instance_id=head.channel_instance_id,
                conversation_id=head.conversation_id,
                sender_channel_user_id=head.sender_channel_user_id,
                messages=batch,
                now=head.occurred_at or now,
                quoted_message_ids=quoted_message_ids,
            )
        except Exception as exc:  # pragma: no cover - 兜底，已有更细的日志
            structlog.get_logger(__name__).warning(
                "auto_reply.knowledge_learn_failed", error_type=type(exc).__name__
            )

    async def _knowledge_memory(
        self,
        item: PendingMessage,
        *,
        record_sources: Callable[[Sequence[str]], None] | None = None,
        record_delivery_sources: Callable[[Sequence[str]], None] | None = None,
        allow_confirmation: bool = False,
    ) -> str:
        """把授知库里的话注入 Prompt。**跨会话**，所以不按会话 ID 收窄。"""
        if self._knowledge is None:
            return ""
        text = _text_of(item.content) or ""
        catalog = self._personal_memory
        now = self._clock.now()

        async def request_confirmation(knowledge_id: str) -> None:
            if catalog is not None:
                await catalog.request_confirmation(item, knowledge_id=knowledge_id, now=now)

        try:
            return await self._knowledge.block(
                tenant_id=item.tenant_id,
                channel_instance_id=item.channel_instance_id,
                conversation_id=item.conversation_id,
                sender_channel_user_id=item.sender_channel_user_id,
                text=text,
                direct=item.conversation_kind is ConversationKind.DIRECT,
                now=now,
                record_sources=record_sources,
                record_delivery_sources=record_delivery_sources,
                request_confirmation=(
                    request_confirmation
                    if allow_confirmation
                    and catalog is not None
                    and item.conversation_kind is ConversationKind.GROUP
                    and _is_directed(item, self._config.agent_channel_user_id)
                    else None
                ),
            )
        except Exception as exc:
            structlog.get_logger(__name__).warning(
                "auto_reply.knowledge_memory_failed", error_type=type(exc).__name__
            )
            return ""

    def _person_directory(self) -> PersonDirectory:
        """「这个人是谁」的唯一入口（懒构造，按已注入的端口拼）。

        生产环境由组合根注入 ``directory=``（同一个类）；测试里传的是
        ``encounters=`` / ``named_people=`` / ``memory=`` 这些零件，这里把它们
        拼成同一个 ``LocalPersonDirectory``——**只有一份实现，两种供给方式**，
        不是两条并存的逻辑。
        """
        if self._directory is None:
            self._directory = LocalPersonDirectory(
                aliases=self._aliases,
                encounters=_NullEncounters() if self._encounters is None else self._encounters,
                named_people=self._named_people,
                memory=self._memory,
            )
        return self._directory

    async def _describe_named_people(self, item: PendingMessage) -> str:
        """这句话里提到的**别人**，把他们"是谁"补进画像。

        只做两件事：把称呼映射到具体的人、把他**群内可见**的画像带一句。
        刻意不查隐私类事实（``include_sensitive=False``），也刻意只取前 2 个——
        群聊里一屏能带的信息量有限，多了会把当前对话挤掉。
        """
        if self._named_people is None:
            return ""
        text = _text_of(item.content)
        if not text:
            return ""
        try:
            named = await self._person_directory().named_in(
                tenant_id=item.tenant_id,
                channel_type=item.channel_type,
                channel_instance_id=item.channel_instance_id,
                conversation_id=item.conversation_id,
                text=text,
                at=item.occurred_at,
                # 私聊里跨会话查：被问的人可能从没在这个私聊说过话。
                # 群聊保持会话内——别的群的人不该被搬进这个群（R1 红线）。
                any_conversation=self._config.cross_session_memory_enabled
                and item.conversation_kind is ConversationKind.DIRECT,
                include_sensitive=False,
            )
        except Exception as exc:  # pragma: no cover - 只读查询兜底
            structlog.get_logger(__name__).warning(
                "auto_reply.named_people_failed", error_type=type(exc).__name__
            )
            return ""
        blocks: list[str] = []
        for person in named:
            if person.channel_user_id == item.sender_channel_user_id:
                continue
            if person.facts:
                blocks.append(f"【{person.name}】就是你说的这个人：{person.facts}")
            else:
                blocks.append(f"【{person.name}】是你在这个群里认识的人，但你只知道名字。")
        return "\n".join(blocks)

    async def _memory_source_refs(self, item: PendingMessage) -> tuple[str, ...]:
        corrector = self._memory_corrector
        if corrector is None:
            raise RuntimeError("memory source guard is not configured")
        source_ids = await corrector.source_message_ids(
            tenant_id=item.tenant_id,
            channel_type=item.channel_type,
            channel_instance_id=item.channel_instance_id,
            channel_user_id=item.sender_channel_user_id,
            seen_at=item.occurred_at,
            include_sensitive=item.conversation_kind is ConversationKind.DIRECT,
        )
        refs = {f"msg:{source_id}" for source_id in source_ids}
        if self._commitments is not None:
            refs.update(
                await self._commitments.source_references(
                    tenant_id=item.tenant_id,
                    conversation_id=item.conversation_id,
                )
            )
        return tuple(sorted(refs))

    async def _quota_decision(
        self,
        item: PendingMessage,
        now: datetime,
        *,
        force_proactive: bool = False,
        continuation: bool = False,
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

        # 主动/被动由"对方有没有直接找我"决定。
        directed = _is_directed(item, self._config.agent_channel_user_id)
        # ``force_proactive``：主动接话头时，那条旧消息在私聊里本来算 directed，
        # 但这一轮是她自己挑起的，必须计主动额度（比被动严一个量级）。
        #
        # ``continuation`` 单独一类（``SendKind.AMBIENT``）：没人点她，她自己接了话。
        # 记被动等于"只要有人说话我就能说"（2026-11-23 那个群两分钟六条就是这么来的），
        # 记主动又会让 ``proactive_daily=1`` 把"对方接着说、她接着聊"整个掐死。
        # 它的约束是短/中窗口预算，见 ``SendQuotaConfig.ambient_*``。
        if force_proactive:
            kind = SendKind.PROACTIVE
        elif continuation and not directed:
            kind = SendKind.AMBIENT
        else:
            kind = SendKind.PASSIVE

        # **跨会话**的主动总次数。单群上限只能保证"她在一个群里不吵"，
        # 群一多就会线性放大，而主动发言量恰好是风控重点看的维度。
        # 查不到就当没超（``None``）：读不到总量不该让她一句话都不敢说，
        # 单群额度与 rhythm 节流仍然是有效护栏。
        global_proactive: int | None = None
        if kind is SendKind.PROACTIVE:
            try:
                global_proactive = await self._send_ledger.count_proactive(
                    since=now - timedelta(hours=24)
                )
            except Exception as exc:  # 仓储异常 / 旧替身没有这个方法，都退回"不检查"
                structlog.get_logger(__name__).warning(
                    "auto_reply.global_proactive_failed", error=str(exc)
                )
        scope = (
            SendScope.DIRECT
            if item.conversation_kind is ConversationKind.DIRECT
            else SendScope.GROUP
        )
        return self._quota.decide(
            records, kind=kind, scope=scope, now=now, global_proactive_used=global_proactive
        )

    async def _follow_up_once(self, now: datetime) -> AutoReplyTick:
        """看有没有悬着的话头值得她补一句（P5）。

        **默认关闭**（``AutoReplyConfig.follow_up_enabled=False``）：主动开口是
        最容易被判"机器"的行为，必须先在私聊上灰度、确认配额与措辞都对，
        再考虑放开。关着时这条路径不查库、不花一次调用。

        **只在私聊**：群聊里没人说话是常态，主动抛话题是最强的机器指纹
        （P 系列文档 §6.4 明确不做）。
        """
        if not self._config.follow_up_enabled:
            return AutoReplyTick()

        try:
            threads = await self._source.find_open_threads(
                since=now - self._config.follow_up_lookback,
                limit=self._config.follow_up_limit,
            )
        except Exception as exc:  # pragma: no cover - 只读查询兜底
            structlog.get_logger(__name__).warning("auto_reply.open_threads_failed", error=str(exc))
            return AutoReplyTick(error="open_threads_failed")

        agent_id = self._config.agent_channel_user_id
        for item in threads:
            from_agent = item.sender_channel_user_id == agent_id
            if from_agent and not self._config.follow_up_open_loop:
                continue
            thread = detect(
                _text_of(item.content),
                from_agent=from_agent,
                since=item.occurred_at,
                now=now,
                # 群聊里的"回头聊"不算欠账（SQL 已只返回私聊，这里是第二道）。
                allow_open_loop=self._config.follow_up_open_loop,
            )
            if thread is None:
                continue

            quota = await self._quota_decision(item, now, force_proactive=True)
            if quota is not None and not quota.allowed:
                # 额度用完了：不是"这条不能发"，而是"今天已经主动过了"。
                # 静默跳过即可，不写 chat_actions——额度明天会恢复。
                continue

            command = to_produce_command(
                item,
                config=self._config,
                quota=quota,
                channel_user_id=item.sender_channel_user_id,
                # 主动开口不需要偏好命中：它已经由"话头悬着"驱动。
                follow_up=follow_up_instruction(thread, is_direct=True),
            )
            result = await self._produce.handle(command)
            if isinstance(result, Err):
                return AutoReplyTick(scanned=len(threads), error=result.error.code)
            if result.value.sendable:
                return AutoReplyTick(scanned=len(threads), message_id=item.message_id)
            # 她决定不接这一句是正常的（"答不上来就别开口"）。继续看下一个话头。

        return AutoReplyTick(scanned=len(threads))

    def _chime_in_blocker(
        self,
        item: PendingMessage,
        history_messages: Sequence[HistoryMessage],
        *,
        now: datetime,
        current_message_count: int = 1,
    ) -> str | None:
        """除了"她关心这个话题"，还要过这几关才允许主动插话。

        返回拦截原因（写日志用），``None`` 表示可以插。**四条都是真机上
        会被骂的行为**，不是洁癖：

        * ``mentions_other`` —— 那条消息 @ 了别人，是在跟别人说话。她插进
          两个人正在进行的对话里，比接错话题更招人烦。
        * ``group_not_alive`` —— 群里 6 小时没人说话，她突然接一句旧话题。
          这证明她一直在盯着屏幕等人提到火锅，比"答得不自然"更像机器。
        * 被 @ 时不走这条路（``_preference_snapshot`` 已返回空快照）。
        """
        agent_id = self._config.agent_channel_user_id
        text = _text_of(item.content)
        if not text:
            return "empty_text"
        if _mentions_other(item.content, agent_id) or _quotes_other(
            item.content, agent_id, item.sender_channel_user_id
        ):
            return "mentions_other"
        if item.conversation_kind is not ConversationKind.DIRECT and not self._group_is_alive(
            history_messages, now=now, current_message_count=current_message_count
        ):
            return "group_not_alive"
        return None

    def _group_is_alive(
        self,
        history_messages: Sequence[HistoryMessage],
        *,
        now: datetime,
        current_message_count: int = 1,
    ) -> bool:
        """群里现在有人在聊吗。

        **含当前这条消息**：历史查询是按 ``< cursor`` 取的，不含它，
        所以这里要 ``+1``。要求"最近 30 分钟内至少 2 条别人发的消息"，
        等于"除了这一句，还有人在说话"。

        判据刻意用确定性规则而不是模型判断：这条链路上任何一次额外的
        模型调用都会变成延迟和成本，而"群里热不热"用时间窗就够准。
        """
        cutoff = now - self._config.interest_alive_window
        # 兴趣连发批次中的每条消息都算当前群聊活动，不能只把批尾算成"当前这条"。
        others = max(1, current_message_count)
        for message in history_messages:
            if message.sender_channel_user_id == self._config.agent_channel_user_id:
                continue
            if message.occurred_at >= cutoff:
                others += 1
        return others >= self._config.interest_alive_min_messages

    async def _preference_snapshot(self, item: PendingMessage) -> PreferenceSnapshot:
        """这条消息命中了她的哪条口味（A3/A4）。

        **只在"没人点她"时才算**：被 @ 了就该回，没有必要先证明"这事我关心"，
        白花一次嵌入。

        **与旧实现的关键区别**：旧版算的是"这条消息与**发言人自己**兴趣的
        相似度"——那条判据从设计上就不成立（群里 A 聊他自己喜欢的摄影，
        她凭什么插话？）。真人是「这事**我也**在乎」才接话，所以现在打的
        是她自己的偏好。

        任何一步缺失都退回"她什么都不在乎"，**不抛异常**：偏好是增强项，
        没有依据就不该插嘴。
        """
        if self._preferences is None:
            return PreferenceSnapshot()
        if _is_directed(item, self._config.agent_channel_user_id):
            return PreferenceSnapshot()
        text = _text_of(item.content)
        if not text:
            return PreferenceSnapshot()
        try:
            return await self._preferences.load(
                agent_id=self._config.agent_channel_user_id,
                text=text,
                tenant_id=item.tenant_id,
                channel_type=item.channel_type,
                channel_instance_id=item.channel_instance_id,
            )
        except Exception as exc:  # pragma: no cover - Port 约定不抛，兜底
            structlog.get_logger(__name__).warning("auto_reply.preference_failed", error=str(exc))
            return PreferenceSnapshot()

    async def _preference_snapshot_for_turn(self, turn: PendingTurn) -> PreferenceSnapshot:
        if self._preferences is None:
            return PreferenceSnapshot()
        texts = tuple(_text_of(item.content) for item in turn.items)
        try:
            return await self._preferences.load_batch(
                agent_id=self._config.agent_channel_user_id,
                texts=texts,
                tenant_id=turn.tail.tenant_id,
                channel_type=turn.tail.channel_type,
                channel_instance_id=turn.tail.channel_instance_id,
            )
        except Exception as exc:  # pragma: no cover - Port 约定不抛，兜底
            structlog.get_logger(__name__).warning(
                "auto_reply.preference_batch_failed",
                message_count=len(turn),
                error=str(exc),
            )
            return PreferenceSnapshot()

    async def _observe(
        self,
        item: PendingMessage,
        history: str,
        *,
        raise_on_failure: bool = False,
    ) -> bool:
        """抽取本条消息里的事实。

        低信息量的消息（"嗯""好的""哈哈"）不送抽取：既浪费一次模型调用，
        也不可能含稳定事实。这个预筛是"每条都抽"与"贵到不敢抽"之间的折中。
        """
        if self._memory is None:
            return True
        text = semantic_text(_text_of(item.content) or "")
        if not text or is_low_information(text):
            return True
        try:
            outcome = await self._memory.observe(
                tenant_id=item.tenant_id,
                workspace_id=item.workspace_id,
                channel_type=item.channel_type,
                channel_instance_id=item.channel_instance_id,
                channel_user_id=item.sender_channel_user_id,
                conversation_id=item.conversation_id,
                source_message_id=item.message_id,
                text=text,
                history=history,
                occurred_at=item.occurred_at,
            )
            if outcome.source_blocked:
                return False
            if outcome.error:
                if raise_on_failure:
                    raise RuntimeError(f"memory_observation_failed:{outcome.error}")
                structlog.get_logger(__name__).warning(
                    "auto_reply.memory_observe_failed",
                    message_id=item.message_id,
                    reason_code=outcome.error,
                )
                return False
            return True
        except Exception as exc:  # pragma: no cover - Port 约定不抛，兜底
            if raise_on_failure:
                raise
            structlog.get_logger(__name__).warning(
                "auto_reply.memory_observe_failed", error=str(exc)
            )
            return False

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
