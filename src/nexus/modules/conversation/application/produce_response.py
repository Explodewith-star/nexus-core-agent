"""产出回复的用例：把 ReplyPipeline 接到持久化上。

这是 P4-R1 的接线点。此前 ``ReplyPipeline`` 只接收调用方拼好的
``state`` / ``budget``，没有生产代码去读它们、也没人把结果落库。

一次调用的完整职责：

1. 读 World State 与自治预算（缺失则用默认值初始化，而不是报错）；
2. 跑 ``ReplyPipeline``（决策 → 生成 → 输出门禁）；
3. **只在真正要发时才**扣预算、推进 World State；
4. 无论发不发都写一条 ``chat_actions``（否则无法回答"这条为什么没回"）；
5. 要发时装配 ``CanonicalResponse`` 并写入 outbox。

关键取舍：

* **扣预算的时机**是"生成成功且可发送之后"，不是"决策之后"。生成失败
  没有产生发言，扣能量会让 Agent 因上游故障而逐渐哑掉；
* **no_reply 不写 outbox**。下游只关心"要发什么"，沉默是本地审计事实；
* 整个 ``handle`` 是一个事务。任何一步抛错，state / budget / 审计 / outbox
  全部回滚，不会留下"扣了能量但没发出去"的状态；
* 模型自称沉默（``draft.suppressed``）与"规则判定不回复"都记 ``no_reply``，
  但 ``reason_code`` 不同，便于区分是策略拦的还是模型自己不想说。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import structlog

from nexus.contracts.canonical_event import ChannelType
from nexus.contracts.canonical_response import CanonicalResponse, OutboundPart1
from nexus.modules.access.api import AccessControl, Role
from nexus.modules.conversation.application.claim_extraction import (
    ClaimExtractor,
    drop_claims,
)
from nexus.modules.conversation.application.content import message_voice_modality
from nexus.modules.conversation.application.empathy import EmpathyReader
from nexus.modules.conversation.application.evidence import Downgrade, verify_claims
from nexus.modules.conversation.application.knowledge import asks_to_recite
from nexus.modules.conversation.application.memory_tools import ToolContext
from nexus.modules.conversation.application.mind import MindService
from nexus.modules.conversation.application.ports import (
    ConversationUnitOfWork,
    EvidenceItem,
    EvidenceRepository,
    OutboxMessage,
)
from nexus.modules.conversation.application.preference import PreferenceService
from nexus.modules.conversation.application.prompt import StableBlocks
from nexus.modules.conversation.application.reply_pipeline import (
    ReplyOutcome,
    ReplyPipeline,
    ReplyPipelineCommand,
)
from nexus.modules.conversation.application.response import (
    ResponseContext,
    build_idempotency_key,
    build_response,
    total_cost_micro_usd,
)
from nexus.modules.conversation.application.role_relationships import (
    RoleRelationshipReader,
    RoleUse,
)
from nexus.modules.conversation.application.sticker_collection import StickerCollectionService
from nexus.modules.conversation.domain.autonomy import AutonomyBudget, AutonomyRules
from nexus.modules.conversation.domain.mind import count_hostility, parse_appraisal
from nexus.modules.conversation.domain.output_policy import (
    Claim,
    DisclosureScope,
)
from nexus.modules.conversation.domain.participation import (
    GroupControl,
    ParticipationDecision,
    ParticipationReason,
    ParticipationSignal,
    TurnContext,
    group_control,
    is_continuation,
)
from nexus.modules.conversation.domain.send_quota import SendQuotaDecision
from nexus.modules.conversation.domain.social import (
    STICKER_DELIVERY_PREFIX,
    SocialScope,
    developer_context,
)
from nexus.modules.conversation.domain.tasks import (
    ENHANCEMENT_MAX_ATTEMPTS,
    TaskLease,
    TaskSpec,
    TaskState,
)
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.modules.conversation.domain.voice_policy import (
    VoiceConfig,
    VoiceReason,
    decide_voice,
    is_speakable,
)
from nexus.modules.conversation.domain.world_state import (
    DIRECTED_FOLLOWUP_WINDOW,
    AgentActed,
    ConversationState,
    ObligationConsumed,
    active_pending_questions,
    reduce,
)
from nexus.shared.application.clock import Clock
from nexus.shared.application.llm import LlmImage, LlmUsage
from nexus.shared.application.result import Err, Ok, Result
from nexus.shared.application.tracing import Tracer, observe_span
from nexus.shared.domain.errors import DomainError, InvalidValueError
from nexus.shared.domain.sensitivity import Sensitivity

LOGGER = structlog.get_logger(__name__)

UNSUPPORTED_CLAIMS_REASON = "unsupported_claims"
EVIDENCE_RECOVERED_REASON = "evidence_recovered"
EVIDENCE_FALLBACK_REASON = "evidence_verification_fallback"
#: 核验把整条回复删光、重生成仍不过时发的那句。
#:
#: 原文是「这条回复里的信息我没能核实，请换个说法再告诉我。」——那是**系统
#: 元数据当台词**：用户并没有说什么需要"核实"的话，而且这句话还会被回采成
#: "用户说的"，下一轮直接进上下文（2026-11-25 实测 09:13 就是这样）。改成人话：
#: 承认自己想岔了、把话头递回去，不给用户看门禁。
_EVIDENCE_FALLBACK = "这个我一时想不起来了，你再提醒我一句？"
_EVIDENCE_REPAIR_INSTRUCTION = (
    "上一版回复包含无法核实的陈述，必须重新作答。只依据本轮消息和已提供的材料，"
    "不要编造对方以前说过、做过的事，也不要声称任何名单或权限操作已经完成。"
    "材料不足时直接回答当前问题或明确问一句，不得沉默。"
)
#: 影子模式下"本来会发"的审计码。用独立理由码而不是复用 ``interest_match``：
#: 审查时要能一条 SQL 只捞影子记录，混在一起就分不清哪些是真发过的。
SHADOW_REASON = "interest_shadow"
"""陈述核验拦下整条回复时写进 ``draft.reason`` 的机器码。

审计码要能区分「模型自己不想说」和「门禁拦下」：两者的排查方向完全相反
（前者调 Prompt，后者看证据池与抽取范围）。
"""

_WECHAT_VOICE_CAPABILITY = (
    "这次回复在已配置语音功能的微信会话里。符合本轮规则时，微信通道可以尝试发原生语音。"
    "说到语音功能时按这个事实回答，别沿用历史里说只能打字的说法，也别声称消息已经发出。"
)
_WECHAT_VOICE_REQUEST = (
    "对方明确点播了语音。用 reply 给出一段自然、可直接朗读的话。"
    "单条语音最多 {max_chars} 字（含标点）。"
    "尽量一句话说清重点，有指定台词就直接说台词。复杂问题确实无法一句说清时，仍应保留必要信息。"
    "尽量省掉引用与 @。"
)
_VOICE_REWRITE_TIMEOUT_SECONDS = 10.0
_VOICE_DENIAL_CLAUSE = re.compile(
    r"(?:语音(?:我)?(?:发不出来|发不了|发不出)|"
    r"我(?:发不出来|发不了|发不出)(?:微信)?语音|"
    r"我(?:还|暂时)?(?:不会|不能|没法|无法|不支持)(?:发(?:送)?)?(?:微信)?语音|"
    r"(?:我)?(?:就)?只能(?:打字|发文字|用文字回复?))"
)
_VOICE_CLAUSE_END = re.compile(r"(?<=[，,。！!？?；;])")
_VOICE_CAPABILITY_QUESTION = re.compile(
    r"(?:^|\s)(?:你)?(?:现在|还)?(?:能(?:不能)?|会(?:不会)?|可以|支持)"
    r"(?:在群里)?(?:发(?:一条|个|条|送)?语音|用语音回(?:复|我)?)"
    r"(?:吗|嘛|么)?[?？]?\s*$"
)

DEFAULT_MODEL = "deepseek-flash"

MERGED_REASON_PREFIX = "merged_into:"
"""被合并进另一条消息的回复里（W5）。后缀是真正发送的那条消息 ID。"""

MERGED_OVERFLOW_REASON = "merged_overflow"
"""超出单批上限、被这一批挤掉。与 ``merged_into:`` 分开：前者是"我读过但没纳入"，
后者是"我把它算在这次回复里"——排查"为什么这句话没被回答"时，两者结论完全不同。"""

TURN_COVERED_REASON = "covered_by_turn"
"""这条消息在她上一次开口**之前**就到了，属于已经被回答过的那一轮。

不是"我不想回"，也不是"被合并进某条回复"：那一刻她已经说完，这条消息只作为
背景进了下一轮的历史。留这一行是因为 ``chat_actions`` 兼作"这条消息决策过没有"
的标记——不写就会被反复重判。
"""


@dataclass(frozen=True, kw_only=True)
class ProduceResponseCommand:
    """一次"对这条消息要不要回、回什么"的请求。

    ``signal`` 由调用方（渠道适配器）构造：是否私聊、是否被 @、是否引用
    Agent 的消息，这些只有渠道侧知道，不能靠文本猜。
    """

    tenant_id: str
    task_leases: tuple[TaskLease, ...] = ()
    images: tuple[LlmImage, ...] = ()
    image_error: str = ""
    media_note: str = ""
    """部分媒体没读到时的提示（仍用已读到的图生成回复，但要告诉模型有东西没看到）。"""
    conversation_id: str
    message: IncomingMessage
    signal: ParticipationSignal
    stable: StableBlocks
    channel_type: str
    channel_instance_id: str
    scope: DisclosureScope = DisclosureScope.CURRENT_CONVERSATION
    sensitivity: Sensitivity = Sensitivity.PUBLIC
    workspace_id: str | None = None
    claims: tuple[Claim, ...] = ()
    memory: str = ""
    recent_messages: str = ""
    recalled_messages: str = ""
    forced_reply: str = ""
    """由系统模板产生的回复，设置后**不再调用模型**。
    用途是遗忘确认这类"必须是确定性文案"的回复：让模型生成"要删吗"的问句，
    它可能在问句里自行判断该删哪些、甚至在没人确认时就说"已经删好了"。
    """
    system_action_code: str = ""
    """Closed audit code for a deterministic system reply."""
    use_old_memory: bool = True
    allow_memory_learning: bool = True
    conversation_segments_enabled: bool = False
    """Allow a recent unanswered explicit group question to authorize one follow-up."""
    memory_source_fence_required: bool = False
    """Require the channel to preflight the reply target before sending."""
    evidence: tuple[EvidenceItem, ...] = ()
    """本轮真的喂给过模型的材料（当前消息 / 最近对话 / 召回片段 / 画像事实）。

    陈述核验的证据池只从这里取：模型引用了池外的 id 就说明它在编。
    """
    memory_source_refs: tuple[str, ...] = ()
    delivery_source_message_ids: tuple[str, ...] = ()
    """Source IDs for structured memory inserted into this response prompt."""
    preference_source_messages: tuple[tuple[str, str], ...] = ()
    """Transient original-message text used to attach learned preferences to exact sources."""
    tool_context: ToolContext | None = None
    """非 ``None`` 时这一轮开放记忆查询工具（G1）。

    它携带可见范围（私聊/群聊、发言人、会话）；越权保护在执行器里，不在提示词里。
    """
    quoted: str = ""
    """这条消息**引用的那段内容**（被引用的纯文本；图片与语音由通道另外附加）。

    必须与 ``signal.text`` 分开：后者是"他这次说的话"，参与决策、敌意计数、
    群控判定、记忆抽取全按它算。把引用内容混进去，"他引用了别人骂人的话"
    会被算成他自己在骂。但模型又必须看得到——引用后追问"你什么意思"、
    "这段你记住"，答不了就是因为这一项缺失。
    """
    mention_candidates: tuple[tuple[str, str], ...] = ()
    """这个会话里可以真 @ 的人，``(显示名, channel_user_id)``。

    由 worker 从"本会话出现过、且有名字的人"算好传入（含 agent 自己的名字会被排除）。
    **空 = 这一轮不给 @ 能力**，提示词会明确禁止她声称自己 @ 了谁。
    """
    quota: SendQuotaDecision | None = None
    """发送配额结论。``None`` 表示这一轮没配配额（不检查）。

    由调用方从发送流水算好传入，因为算它要查库；参与策略本身是纯函数。
    """
    budget_rules: AutonomyRules | None = None
    max_chars: int = 200
    addressed_to: str = ""
    """当前发言人在历史里的称呼（``成员2`` / ``对方``）。空串表示不标。"""
    merged_message_ids: tuple[str, ...] = ()
    """这一次回复**同时覆盖**的同批消息（W5 消息聚合）。

    必须写 ``kind='merged'`` 行：``find_pending`` 靠"这条消息有没有
    ``chat_actions`` 行"判断决策过没有，漏写一条就会被反复重判、反复烧调用。
    不计入发送配额——配额只数 ``kind='reply'``。
    """
    overflow_message_ids: tuple[str, ...] = ()
    """超出单批上限、被这一批**挤掉**的消息（``merged_overflow``）。

    它们同样要留痕，否则会立刻变成下一批重新处理。审计上要能和正常合并区分开：
    "我读过它但没纳入这次回复"和"我把它算在这次回复里"是两件事。
    """
    batch_size: int = 1
    """本批一共几条消息。>1 时 Prompt 会明确要求"一起回一条，别逐条回"。"""
    short_voice_reply: bool = False
    voice_modality: str | None = None
    channel_user_id: str | None = None
    """这次说话的人在渠道侧的身份。用于查"她对这个人有多熟"。

    ``None`` 表示不注入关系状态（心情仍然注入）。刻意不默认取
    ``command.message.sender_channel_user_id``：聚合批次里批尾未必是"那个
    该被记住的人"，由调用方明确指定比隐式推导可靠。
    """

    shadow: bool = False
    """影子模式：**判断照做、正文照生成，但不发送**。

    只有"她自己想开口"（兴趣命中）时才用得上。目的是在零风险下拿到
    「她本来打算在群里接哪句话、会怎么接」的原文——只看命中率数字没有
    说服力，看原文才能判断阈值和措辞对不对。

    落地方式：不写 outbox、不推进会话状态（``last_agent_action``），
    ``chat_actions`` 记 ``kind='no_reply'`` + ``reason_code='interest_shadow'``，
    并把打算说的话写进 ``model_reason``。**不能记成 ``kind='reply'``**——
    那会让发送账本把它算成真的说了一句，把主动额度白白吃掉。
    """
    follow_up: str = ""
    """她自己挑起的这一轮（P5）：为什么要现在开口。

    非空即表示**没有新消息**——她回头看了一个悬着的话头。它会作为
    额外指令进入提示词，同时让参与策略走 ``FOLLOW_UP`` 分支、额度计主动。
    """
    preference: str = ""
    """这条消息命中了她哪条口味、她会怎么反应。由 worker 算好传入。

    为什么由 worker 算：它已经读了这条消息的正文，而且参与决策也要用同一个
    分数。在 produce_response 里再算一次会多一次 embedding 调用。
    """
    turn: TurnContext | None = None
    """这个会话里"上一轮是谁在跟她说"。对话延续判定要它（第二阶段）。

    由 ``AutoReplyWorker`` 从回复决策账本的目标消息算出；不能从相邻气泡猜对象。
    """
    group_controls_enabled: bool = False


@dataclass(frozen=True, kw_only=True)
class ProduceResponseResult:
    outcome: ReplyOutcome
    response: dict[str, object]
    sendable: bool
    budget_created: bool = False
    downgrades: tuple[Downgrade, ...] = ()
    """证据核验未通过、被降级为 unsupported 的陈述。非空即表示本次回复
    本可发送、但因证据不可信被门禁拦下。"""


class ProduceResponseHandler:
    def __init__(
        self,
        uow_factory: Callable[[], ConversationUnitOfWork],
        clock: Clock,
        pipeline: ReplyPipeline,
        *,
        claim_extractor: ClaimExtractor | None = None,
        mind: MindService | None = None,
        empathy: EmpathyReader | None = None,
        preferences: PreferenceService | None = None,
        access: AccessControl | None = None,
        social_enabled: bool = False,
        developer_public: bool = False,
        agent_channel_user_id: str = "",
        agent_display_name: str = "",
        tracer: Tracer | None = None,
        voice: VoiceConfig | None = None,
        stickers: StickerCollectionService | None = None,
        role_relationships: RoleRelationshipReader | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._pipeline = pipeline
        self._claim_extractor = claim_extractor
        #: ``None`` = 她没有偏好系统，不会长出新爱好（也不注入命中）。
        self._preferences = preferences
        #: ``None`` = 没接入心智状态，回复与引入之前逐字节一致。
        self._mind = mind
        #: ``None`` = 不做回复前的情绪评估（多一次模型调用）。
        self._empathy = empathy
        self._access = access
        self._social_enabled = social_enabled
        self._developer_public = developer_public
        self._agent_channel_user_id = agent_channel_user_id
        self._agent_display_name = agent_display_name
        self._tracer = tracer
        #: ``None`` = 不筛语音（行为与引入前逐字一致）。
        self._voice = voice
        #: ``None`` = 不做表情收藏决策（默认，且默认还要影子模式）。
        self._stickers = stickers
        self._role_relationships = role_relationships

    async def _read_role(self, scope: SocialScope, message_id: str) -> RoleUse | None:
        if self._role_relationships is None:
            return None
        try:
            return await self._role_relationships.for_message(scope, message_id)
        except Exception as exc:
            LOGGER.warning("persona_role.read_failed", error_type=type(exc).__name__)
            return None

    async def _collect_stickers(
        self,
        command: ProduceResponseCommand,
        reply: ReplyOutcome,
        now: datetime,
    ) -> tuple[str, ...]:
        """对方发了表情且她真的喜欢 → 记一次收藏决策。

        放在**生成之后**：评分最重的一维是 ``sticker_like``（她看到这张图的反应），
        而那只有这一轮才有。任何异常都吞掉——收藏是增强项，
        绝不能让它把一条已经生成好的回复搞丢。
        """
        service = self._stickers
        if service is None or reply.draft is None:
            return ()
        try:
            return await service.evaluate(
                tenant_id=command.tenant_id,
                channel_instance_id=command.channel_instance_id,
                message_id=command.message.message_id,
                sender_channel_user_id=command.channel_user_id or "",
                sticker_like=reply.draft.sticker_like,
                image_gist=reply.draft.image_gist,
                now=now,
            )
        except Exception as exc:
            LOGGER.warning("sticker.collect_failed", error_type=type(exc).__name__)
            return ()

    async def handle(
        self, command: ProduceResponseCommand
    ) -> Result[ProduceResponseResult, DomainError]:
        with observe_span(
            self._tracer,
            "conversation.produce",
            {
                "tenant_id": command.tenant_id,
                "conversation_id": command.conversation_id,
                "message_id": command.message.message_id,
                "batch_size": command.batch_size,
            },
        ) as span:
            result = await self._handle(command)
            if span is not None:
                if isinstance(result, Err):
                    span.record_error(result.error)
                    span.set_attribute("error_code", result.error.code)
                else:
                    span.set_attributes(
                        {
                            "sendable": result.value.sendable,
                            "reason_code": reason_code(result.value.outcome),
                        }
                    )
                    response_id = result.value.response.get("response_id")
                    if isinstance(response_id, str):
                        span.set_attribute("response_id", response_id)
            return result

    async def _handle(
        self, command: ProduceResponseCommand
    ) -> Result[ProduceResponseResult, DomainError]:
        now = self._clock.now()
        downgrades: tuple[Downgrade, ...] = ()
        partner_context = ""
        try:
            if command.task_leases:
                # Short preflight only: do not hold task locks during model IO.
                async with self._uow_factory() as preflight:
                    await _fence_tasks(preflight, command, self._clock.now())
            if self._access is not None:
                access_decision = await self._access.decide_message(
                    tenant_id=command.tenant_id,
                    channel_instance_id=command.channel_instance_id,
                    conversation_id=command.conversation_id,
                    sender_channel_user_id=command.message.sender_channel_user_id,
                    is_direct_message=command.signal.is_direct_message,
                )
                if (
                    access_decision.role is Role.CREATOR
                    and command.message.sender_channel_user_id == self._access.owner_channel_user_id
                ):
                    partner_context = developer_context(
                        verified=True,
                        direct=command.signal.is_direct_message,
                        public=self._developer_public,
                        message_text=command.signal.text,
                    )
                    if partner_context:
                        command = replace(
                            command,
                            evidence=(
                                *command.evidence,
                                EvidenceItem(
                                    ref="doc:verified-app-developer",
                                    text="系统核验：本轮发送者是本应用的开发维护者，不是基础模型训练者。",
                                ),
                            ),
                        )
                elif access_decision.role is Role.OPERATOR and command.signal.is_direct_message:
                    partner_context = (
                        "对方是创造者授权的管理员，可以管理会话名单。管理命令由系统执行；"
                        "没有收到系统确认结果之前，绝不能说名单或权限已经改好。"
                    )
                if not access_decision.allowed:
                    reply = ReplyOutcome(
                        decision=ParticipationDecision(
                            should_reply=False,
                            reason=ParticipationReason.ACCESS_DENIED,
                            message_id=command.message.message_id,
                            estimated_cost=0,
                            confidence=1.0,
                        )
                    )
                    response = _assemble(command, reply, now)
                    async with self._uow_factory() as uow:
                        await _fence_tasks(uow, command, self._clock.now())
                        await uow.actions.record(
                            tenant_id=command.tenant_id,
                            conversation_id=command.conversation_id,
                            kind="no_reply",
                            occurred_at=now,
                            target_message_id=command.message.message_id,
                            reason_code=ParticipationReason.ACCESS_DENIED.value,
                        )
                        await _record_merged(uow, command, now)
                        await _finish_tasks(uow, command, self._clock.now())
                        with observe_span(self._tracer, "conversation.commit"):
                            await uow.commit()
                    return Ok(
                        ProduceResponseResult(
                            outcome=reply,
                            response=response.model_dump(mode="json"),
                            sendable=False,
                        )
                    )

            async with self._uow_factory() as uow:
                state, budget_created, budget = await _load_state_and_budget(uow, command, now)
                control = (
                    group_control(command.signal.text)
                    if command.group_controls_enabled
                    and not command.signal.is_direct_message
                    and not command.forced_reply
                    and not command.signal.proactive
                    and (
                        command.signal.mentioned
                        or command.signal.replies_to_agent
                        or (
                            state.group_paused_until is not None
                            and state.group_paused_until > now
                            and not command.signal.mentions_other
                            and group_control(command.signal.text) is GroupControl.RESUME
                        )
                        or (
                            command.turn is not None
                            and not command.signal.mentions_other
                            and is_continuation(
                                speaker_id=command.signal.sender_id or "",
                                now=now,
                                context=command.turn,
                            )
                        )
                    )
                    else None
                )
                if control is not None:
                    await _fence_tasks(uow, command, self._clock.now())
                    await uow.states.set_group_pause(
                        command.conversation_id,
                        command.message.occurred_at + timedelta(minutes=30)
                        if control is GroupControl.PAUSE
                        else None,
                    )
                    control_reason = (
                        ParticipationReason.GROUP_PAUSED
                        if control is GroupControl.PAUSE
                        else ParticipationReason.GROUP_RESUMED
                    )
                    reply = ReplyOutcome(
                        decision=ParticipationDecision(
                            should_reply=False,
                            reason=control_reason,
                            message_id=command.message.message_id,
                            estimated_cost=0,
                            confidence=1.0,
                        )
                    )
                    await uow.actions.record(
                        tenant_id=command.tenant_id,
                        conversation_id=command.conversation_id,
                        kind="no_reply",
                        occurred_at=now,
                        target_message_id=command.message.message_id,
                        reason_code=control_reason.value,
                    )
                    await _record_merged(uow, command, now)
                    await _finish_tasks(uow, command, self._clock.now())
                    with observe_span(self._tracer, "conversation.commit"):
                        await uow.commit()
                    return Ok(
                        ProduceResponseResult(
                            outcome=reply,
                            response=_assemble(command, reply, now).model_dump(mode="json"),
                            sendable=False,
                        )
                    )
                social_scope = SocialScope(
                    tenant_id=command.tenant_id,
                    channel_type=command.channel_type,
                    channel_instance_id=command.channel_instance_id,
                    agent_id=self._agent_channel_user_id,
                    user_id=command.message.sender_channel_user_id,
                    conversation_id=command.conversation_id,
                    direct=command.signal.is_direct_message,
                )
                if not command.group_controls_enabled:
                    state = replace(state, group_paused_until=None)
                # ``at`` 用**这条消息自己的时间**，不是决策时间：积压把决策推到
                # 5~9 分钟之后时，用决策时间会把"提问之前发出的消息"也算作在回答她
                # ——2026-11-20 实测 21 条 ``direct_question`` 就是这么来的。
                promoted_question = None
                pending_questions = active_pending_questions(
                    state,
                    channel_user_id=command.message.sender_channel_user_id,
                    at=command.message.occurred_at,
                    window=DIRECTED_FOLLOWUP_WINDOW,
                )
                if (
                    command.conversation_segments_enabled
                    and pending_questions
                    and not command.signal.is_directed
                    and not command.signal.mentions_other
                    and not command.signal.proactive
                    and not command.signal.nudged
                    and not (
                        command.group_controls_enabled
                        and state.group_paused_until is not None
                        and state.group_paused_until > now
                    )
                    and group_control(command.signal.text) is None
                    and not command.forced_reply
                ):
                    command = replace(
                        command,
                        signal=replace(command.signal, addressed_to_agent=True),
                    )
                    promoted_question = pending_questions[0]
                social = None
                social_enabled = self._social_enabled and bool(self._agent_channel_user_id)
                role_use = None
                if command.use_old_memory and not command.forced_reply and self._access is not None:
                    role_use = await self._read_role(social_scope, command.message.message_id)
                if role_use is not None:
                    role_context = role_use.context()
                    partner_context = "\n".join(filter(None, (partner_context, role_context)))
                    command = replace(
                        command,
                        evidence=(
                            *command.evidence,
                            EvidenceItem(
                                ref=f"doc:persona-role-{role_use.grant_id}", text=role_context
                            ),
                        ),
                        memory_source_fence_required=True,
                        memory_source_refs=(*command.memory_source_refs, role_use.source_ref),
                    )
                if command.use_old_memory and social_enabled:
                    social = await uow.social.context(
                        social_scope,
                        message_ids=(*command.merged_message_ids, command.message.message_id),
                        at=now,
                        require_reflection_sources=command.memory_source_fence_required,
                    )
                    partner_context = "\n".join(
                        part for part in (partner_context, social.text) if part
                    )
                    if social.evidence_ref:
                        command = replace(
                            command,
                            evidence=(
                                *command.evidence,
                                EvidenceItem(
                                    ref=social.evidence_ref,
                                    text=social.evidence_text,
                                ),
                            ),
                        )

                snapshot = (
                    await self._mind.load(
                        uow,
                        channel_user_id=command.channel_user_id,
                        now=now,
                        tenant_id=command.tenant_id,
                        channel_type=command.channel_type,
                        channel_instance_id=command.channel_instance_id,
                        text=command.signal.text,
                        # 私聊才注入反思：见 ``MindService.load`` 的说明。
                        include_reflections=command.signal.is_direct_message,
                        relationship_override=social.relationship if social is not None else None,
                        reflections_override=social.reflections if social is not None else None,
                    )
                    if command.use_old_memory and self._mind is not None
                    else None
                )
                if snapshot is not None and command.memory_source_fence_required:
                    command = replace(
                        command,
                        memory_source_refs=tuple(
                            dict.fromkeys(
                                (
                                    *command.memory_source_refs,
                                    *(f"msg:{item}" for item in snapshot.source_message_ids),
                                )
                            )
                        ),
                    )

                # 回复前的共情评估（一次额外模型调用）。**失败无声**：
                # 读不出来就不注入，主链路照常生成——宁可少一层共情，
                # 也不能让人收不到回复。
                empathy_text = ""
                empathy_usage: LlmUsage | None = None
                if self._empathy is not None and not command.forced_reply:
                    read = await self._empathy.read(
                        text=command.signal.text or "",
                        context=command.recent_messages,
                    )
                    if read is not None:
                        empathy_text = read.render()
                        if read.usage.input_tokens or read.usage.output_tokens:
                            empathy_usage = read.usage

                verified = await verify_claims(
                    command.claims,
                    repository=uow.evidence,
                    conversation_id=command.conversation_id,
                    requester=command.message.sender_channel_user_id,
                    at=command.message.occurred_at,
                    target_message_id=command.message.message_id,
                )
                downgrades = verified.downgrades

                tool_source_refs: set[str] = set()
                tool_delivery_sources: set[str] = set()
                tool_context = command.tool_context
                if tool_context is not None and command.memory_source_fence_required:
                    tool_context = replace(
                        tool_context,
                        now=now,
                        record_sources=tool_source_refs.update,
                        record_delivery_sources=tool_delivery_sources.update,
                    )
                modality = _voice_modality(command, agent_display_name=self._agent_display_name)
                voice_configured = (
                    self._voice is not None
                    and self._voice.enabled
                    and command.channel_type == ChannelType.wechat_desktop.value
                    and not command.system_action_code
                    and not (command.signal.proactive or command.signal.nudged)
                )
                voice_request = self._voice if voice_configured and modality == "voice" else None
                pipeline_command = ReplyPipelineCommand(
                    short_voice_reply=(
                        command.short_voice_reply
                        and self._voice is not None
                        and self._voice.enabled
                        and not (command.images or command.image_error or command.media_note)
                    ),
                    conversation_id=command.conversation_id,
                    message=command.message,
                    signal=command.signal,
                    state=state,
                    budget=budget,
                    stable=command.stable,
                    scope=command.scope,
                    sensitivity=command.sensitivity,
                    now=now,
                    memory=command.memory,
                    recent_messages=command.recent_messages,
                    recalled_messages=command.recalled_messages,
                    images=command.images,
                    image_error=command.image_error,
                    forced_reply=command.forced_reply,
                    media_note=command.media_note,
                    claims=verified.claims,
                    max_chars=command.max_chars,
                    quota=command.quota,
                    addressed_to=command.addressed_to,
                    batch_size=command.batch_size,
                    quoted=command.quoted,
                    mention_candidates=command.mention_candidates,
                    tool_context=tool_context,
                    # 「此刻的你」= 她自己的状态 + 她读到的对方情绪。两段都放在
                    # 最前面：状态是"现在"，而记忆和历史都是"之前"。
                    mind="\n".join(
                        part
                        for part in (
                            snapshot.render() if snapshot is not None else "",
                            empathy_text,
                        )
                        if part
                    ),
                    partner=partner_context,
                    preference=command.preference,
                    extra_instruction="\n".join(
                        part
                        for part in (
                            command.follow_up,
                            command.media_note,
                            _WECHAT_VOICE_CAPABILITY if voice_configured else "",
                            _WECHAT_VOICE_REQUEST.format(max_chars=voice_request.max_chars)
                            if voice_request is not None
                            else "",
                        )
                        if part
                    ),
                    # 总开关同时决定"要不要产出独白"：关掉时提示词逐字回到
                    # 引入之前，这样它才真的能用来隔离问题。
                    collect_thought=snapshot is not None,
                    turn=command.turn,
                    stonewalled=snapshot.stonewalled if snapshot is not None else False,
                    hostility=count_hostility(command.signal.text),
                )
                with observe_span(self._tracer, "conversation.generate") as generation_span:
                    outcome = await self._pipeline.run(pipeline_command)
                    if generation_span is not None and isinstance(outcome, Err):
                        generation_span.record_error(outcome.error)
                if not isinstance(outcome, Ok):
                    return outcome

                reply = outcome.value
                # 共情评估也是一次真实模型调用，必须并进这一轮的成本：
                # 不并的话 ``chat_actions.cost_micro_usd`` 会系统性低估。
                if empathy_usage is not None and reply.draft is not None:
                    reply = replace(
                        reply,
                        draft=replace(
                            reply.draft,
                            usage=_merge_usage(reply.draft.usage, empathy_usage),
                        ),
                    )
                with observe_span(self._tracer, "conversation.verify"):
                    reply, extra_downgrades = await self._verify_extracted_claims(
                        command, reply, repository=uow.evidence
                    )
                downgrades = (*downgrades, *extra_downgrades)
                with observe_span(self._tracer, "conversation.recover"):
                    reply, recovery_downgrades = await self._recover_evidence_reply(
                        command, pipeline_command, reply, repository=uow.evidence
                    )
                downgrades = (*downgrades, *recovery_downgrades)
                if tool_source_refs:
                    command = replace(
                        command,
                        memory_source_refs=tuple(
                            sorted({*command.memory_source_refs, *tool_source_refs})
                        ),
                    )
                voice_question = (
                    command.signal.is_hard_directed
                    and _VOICE_CAPABILITY_QUESTION.search(command.signal.text or "")
                )
                if voice_configured and reply.sendable and (modality == "voice" or voice_question):
                    reply = _remove_voice_denial(reply, requested=modality == "voice")
                voice_body = reply.draft.text if reply.draft is not None else ""
                if voice_request is not None:
                    voice_body = _spoken_reply(voice_body)
                voice_hint = None
                if voice_request is not None and len(voice_body) > voice_request.max_chars:
                    reply, voice_hint, voice_downgrades = await self._fit_explicit_voice(
                        command,
                        pipeline_command,
                        reply,
                        voice_body,
                        voice_request,
                        repository=uow.evidence,
                    )
                    downgrades = (*downgrades, *voice_downgrades)
                if voice_hint is None:
                    voice_hint = self._voice_hint(command, reply, now, voice_body, modality)
                if voice_hint is not None and reply.draft is not None and voice_request is not None:
                    spoken = _spoken_reply(reply.draft.text)
                    reply = replace(reply, draft=replace(reply.draft, text=spoken, parts=()))
                if (
                    role_use is not None
                    and reply.sendable
                    and reply.draft is not None
                    and await self._read_role(social_scope, command.message.message_id) != role_use
                ):
                    reply = replace(
                        reply,
                        draft=replace(reply.draft, suppressed=True, reason="persona_role_changed"),
                    )
                response = _assemble(command, reply, now, voice=voice_hint)
                # 影子模式只拦"本来会真的发出去"的那一档：被规则或门禁
                # 拦下的回复本来就不发，加影子标记只会把审计搞乱。
                shadowed = command.shadow and reply.sendable
                sendable = reply.sendable and not shadowed
                await _fence_tasks(uow, command, self._clock.now())

                if promoted_question is not None:
                    # **用掉**与**已回答**是两件事：这一轮即使最后没发出去
                    # （门禁拦下 / 预算不够 / 模型判沉默），同一条 @ 也不该再
                    # 授权后面每一句话。2026-11-20 实测 21 条 ``direct_question``
                    # 就是"一条 @ 一路授权"造成的。
                    state = reduce(
                        state,
                        ObligationConsumed(
                            question_message_id=promoted_question.message_id,
                            by_message_id=command.message.message_id,
                        ),
                    )

                if sendable:
                    await _advance(uow, command, state, budget, reply, now)
                elif promoted_question is not None:
                    # 没发出去也要落一次状态：``_advance`` 只在发送时调用，
                    # 不写的话"用掉"这件事下一轮就不存在了。
                    await uow.states.save(command.conversation_id, state)

                await uow.actions.record(
                    tenant_id=command.tenant_id,
                    conversation_id=command.conversation_id,
                    kind="reply" if sendable else "no_reply",
                    occurred_at=now,
                    target_message_id=reply.decision.message_id,
                    reason_code=command.system_action_code
                    or (SHADOW_REASON if shadowed else reason_code(reply)),
                    model_reason=(_shadow_note(reply) if shadowed else suppression_reason(reply)),
                    cost_micro_usd=total_cost_micro_usd(
                        response.audit.model_dump() if response.audit is not None else {}
                    ),
                )
                if (
                    sendable
                    and response.action.value == "reply"
                    and reply.draft is not None
                    and (
                        (command.allow_memory_learning and social_enabled)
                        or command.memory_source_fence_required
                    )
                ):
                    source_message_ids = {
                        command.message.message_id,
                        *command.merged_message_ids,
                        *command.delivery_source_message_ids,
                        *tool_delivery_sources,
                    }
                    source_message_ids.update(
                        ref.partition(":")[2]
                        for ref in command.memory_source_refs
                        if ref.startswith("msg:")
                    )
                    source_message_ids.update(
                        item.ref.partition(":")[2]
                        for item in command.evidence
                        if item.ref.startswith("msg:")
                    )
                    await uow.social.queue(
                        social_scope,
                        response_id=response.response_id,
                        source_message_id=command.message.message_id,
                        source_message_ids=tuple(sorted(source_message_ids)),
                        parts=tuple(
                            part.root.text
                            for part in response.content_parts or ()
                            if isinstance(part.root, OutboundPart1)
                        )
                        or (f"{STICKER_DELIVERY_PREFIX}{reply.draft.sticker}",),
                        appraisal=reply.draft.feeling,
                        queued_at=now,
                        track_relationship=command.allow_memory_learning and social_enabled,
                        track_question_obligation=command.conversation_segments_enabled,
                        **({"role_context_used": True} if role_use is not None else {}),
                    )
                await _record_merged(uow, command, now)

                if (
                    command.allow_memory_learning
                    and self._stickers is not None
                    and reply.draft is not None
                    and not shadowed
                ):
                    favorites = await self._collect_stickers(command, reply, now)
                    if favorites:
                        ext = dict(response.ext or {})
                        ext["sticker_favorites"] = list(favorites)
                        response = response.model_copy(update={"ext": ext})

                if sendable:
                    await uow.outbox.add(
                        OutboxMessage(
                            aggregate_type="conversation",
                            aggregate_id=command.conversation_id,
                            event_type="response.ready",
                            payload=response.model_dump(mode="json"),
                        )
                    )

                # 独白与状态**在 outbox 之后**：它们再重要也不能让回复发不出去。
                if (
                    command.allow_memory_learning
                    and self._mind is not None
                    and reply.draft is not None
                ):
                    await _record_thought(uow, command, reply, now)
                    await self._mind.observe(
                        uow,
                        channel_user_id=command.channel_user_id,
                        appraisal=parse_appraisal(reply.draft.feeling),
                        now=now,
                        snapshot=snapshot,
                        # 只有真的说了话才算一次互动。沉默时心情照样变，
                        # 但关系不前进——见 ``MindService.observe``。
                        spoke=sendable and not social_enabled,
                        text=command.signal.text,
                    )
                await self._learn_preference(command, reply, now)
                await _finish_tasks(uow, command, self._clock.now())

                with observe_span(self._tracer, "conversation.commit"):
                    await uow.commit()
        except DomainError as error:
            return Err(error)

        if command.allow_memory_learning:
            await self._record_image_observation(command, reply)
        return Ok(
            ProduceResponseResult(
                outcome=reply,
                response=response.model_dump(mode="json"),
                sendable=sendable,
                budget_created=budget_created,
                downgrades=downgrades,
            )
        )

    async def _learn_preference(
        self,
        command: ProduceResponseCommand,
        reply: ReplyOutcome,
        now: datetime,
    ) -> None:
        """P4：她这轮被打动了、且对方真的推荐了某样东西 → 记一次候选。

        **位置在 outbox 之后、commit 之前**：学不到爱好不该影响回复发出去；
        但它要和这一轮在同一个事务里提交，否则"她当时是什么感觉"和
        "她因此喜欢上了什么"会脱节。

        **G1 在这里的第二重实现**：``endorser`` 取的是**发送者**，
        她自己的消息根本进不到这条路径（她的回复走通道回采，那时
        ``sender == agent``，``PreferenceService.observe`` 会直接拒绝）。
        """
        if not command.allow_memory_learning or self._preferences is None or reply.draft is None:
            return
        candidate = reply.draft.noticed.strip()
        if not candidate:
            return
        try:
            await self._preferences.observe(
                agent_id=command.channel_user_id or "",
                candidate=candidate,
                endorser=command.message.sender_channel_user_id,
                now=now,
                source_messages=command.preference_source_messages,
                source_message_id=command.message.message_id,
                tenant_id=command.tenant_id,
                channel_type=command.channel_type,
                channel_instance_id=command.channel_instance_id,
                source_text=command.signal.text,
                feeling=reply.draft.feeling,
            )
        except Exception as exc:  # pragma: no cover - 学习是增强项
            LOGGER.warning("preference.learn_failed", error=str(exc))

    async def _record_image_observation(
        self,
        command: ProduceResponseCommand,
        reply: ReplyOutcome,
    ) -> None:
        """把她这轮"从图里看到的东西"挂回**那些图片消息**上。

        为什么必须落库：``recent_messages`` 只渲染 ``[图片]`` 占位，图片本身
        存在 Redis 且 1 小时过期。没有这条备注，她下一轮就真的不记得看过什么，
        用户体感是"失忆"——比"没看懂"更糟。

        为什么挂在图片消息上而不是回复上：下次被问起时，被问的是**那张图**。
        ``LlmImage.source_message_id`` 已经告诉她每张图来自哪条消息，不需要猜。

        **为什么用独立事务、放在主事务提交之后**：这一层是增强项，写不进去
        只该留一行 WARNING；但在主事务里捕获写失败没有用——PostgreSQL 会把
        整个事务标记成 aborted，``commit()`` 照样失败，等于一条已经生成好的
        回复被一条备注拖死。
        """
        draft = reply.draft
        if draft is None or not command.images:
            return
        note = draft.image_gist.strip()
        if not note:
            return
        message_ids = list(
            dict.fromkeys(
                image.source_message_id for image in command.images if image.source_message_id
            )
        )
        if not message_ids:
            return
        try:
            async with self._uow_factory() as uow:
                for message_id in message_ids:
                    await uow.messages.attach_observation(message_id, note)
                await uow.commit()
        except Exception as exc:  # pragma: no cover - 观察是增强项
            LOGGER.warning("media.observation_failed", error=str(exc))

    async def _fit_explicit_voice(
        self,
        command: ProduceResponseCommand,
        pipeline_command: ReplyPipelineCommand,
        reply: ReplyOutcome,
        text: str,
        voice: VoiceConfig,
        *,
        repository: EvidenceRepository,
    ) -> tuple[ReplyOutcome, dict[str, str] | None, tuple[Downgrade, ...]]:
        """Try one shorter spoken version while retaining the approved original as fallback."""
        draft = reply.draft
        if (
            draft is None
            or not reply.sendable
            or reply.system_action
            or command.claims
            or pipeline_command.images
            or asks_to_recite(command.signal.text or "")
            or not is_speakable(text)
        ):
            return reply, None, ()
        try:
            async with asyncio.timeout(_VOICE_REWRITE_TIMEOUT_SECONDS):
                regenerated = await self._pipeline.generate(
                    replace(
                        pipeline_command,
                        max_chars=min(voice.max_chars, command.max_chars),
                        tool_context=None,
                        collect_thought=False,
                        extra_instruction=(
                            f"将下方已写好的回复压成一句自然口语，含标点最多 {voice.max_chars} 字。"
                            "保留回答和语气，禁止增加事实，省掉链接、引文与 @。"
                            "直接回答对方，别谈能否发语音。只输出改写后的 reply。\n"
                            f"<original_reply>{text}</original_reply>"
                        ),
                    ),
                    decision=reply.decision,
                )
        except TimeoutError:
            LOGGER.info("voice.rewrite_timeout", message_id=command.message.message_id)
            return reply, None, ()
        if isinstance(regenerated, Err) or regenerated.value.draft is None:
            return reply, None, ()
        shorter = regenerated.value.draft
        spoken = _spoken_reply(shorter.text)
        accounted = replace(
            draft,
            usage=_merge_usage(draft.usage, shorter.usage),
            latency_ms=draft.latency_ms + shorter.latency_ms,
        )
        if (
            not regenerated.value.sendable
            or shorter.truncated
            or not voice.min_chars <= len(spoken) <= voice.max_chars
            or not is_speakable(spoken)
        ):
            return replace(reply, draft=accounted), None, ()
        candidate = replace(reply, draft=replace(accounted, text=spoken, parts=(), truncated=False))
        if _remove_voice_denial(candidate, requested=True) is not candidate:
            return replace(reply, draft=accounted), None, ()
        checked, downgrades = await self._verify_extracted_claims(
            command, candidate, repository=repository, require_verification=True
        )
        if checked.draft is not None:
            accounted = replace(accounted, usage=checked.draft.usage)
            if checked.sendable:
                hint = self._voice_hint(
                    command, checked, pipeline_command.now, checked.draft.text, "voice"
                )
                if hint is not None:
                    return checked, hint, downgrades
        return replace(reply, draft=accounted), None, downgrades

    def _voice_hint(
        self,
        command: ProduceResponseCommand,
        reply: ReplyOutcome,
        now: datetime,
        text: str,
        modality: str,
    ) -> dict[str, str] | None:
        """这一轮是否请通道用语音发（决定在平台，执行在通道）。

        判据全在 ``domain/voice_policy.decide_voice``（纯函数）。这里只做两件事：
        拿正文、把否决原因写日志——**"她为什么没发语音"必须查得清**，否则调采样
        率时只能靠猜。

        ``is_direct`` 取 ``command.signal.is_direct_message``：``IncomingMessage``
        本身不带会话类型（那是渠道概念），而信号里这一位就是"私聊"。
        """
        is_direct = command.signal.is_direct_message
        if (
            self._voice is None
            or reply.draft is None
            or command.system_action_code
            or command.signal.proactive
            or command.signal.nudged
        ):
            return None
        if not is_direct and command.channel_type != ChannelType.wechat_desktop.value:
            return None
        owner_request = bool(
            is_direct
            and modality == "voice"
            and self._voice.unrestricted_owner_chat_id
            and command.conversation_id == self._voice.unrestricted_owner_chat_id
            and command.message.sender_channel_user_id == self._voice.unrestricted_owner_chat_id
        )
        quiet_test = bool(
            modality == "voice"
            and self._voice.test_chat_id
            and command.conversation_id == self._voice.test_chat_id
            and self._voice.test_until is not None
            and now < self._voice.test_until
        )
        kind = "direct" if is_direct else "group"
        decision = decide_voice(
            text=text,
            conversation_kind=kind,
            message_id=command.message.message_id,
            now=now.astimezone(ZoneInfo("Asia/Shanghai")),
            config=self._voice,
            modality=modality,
            allow_quiet_test=quiet_test or owner_request,
        )
        if decision is not VoiceReason.OK:
            LOGGER.info(
                "voice.skip",
                reason=decision.value,
                message_id=command.message.message_id,
                requested=modality == "voice",
                reply_chars=len(text.strip()),
                max_chars=self._voice.max_chars,
            )
            return None
        hint = {
            "mode": "voice",
            "reason": decision.value,
            "conversation_kind": kind,
            "requested": "true" if modality == "voice" else "false",
            "owner_request": "true" if owner_request else "false",
            "source_at": command.message.occurred_at.isoformat(),
        }
        if (
            not is_direct
            and modality == "voice"
            and reply.draft.mention_channel_user_id == command.message.sender_channel_user_id
        ):
            hint["requester_id"] = command.message.sender_channel_user_id
        return hint

    async def _verify_extracted_claims(
        self,
        command: ProduceResponseCommand,
        reply: ReplyOutcome,
        *,
        repository: EvidenceRepository,
        require_verification: bool = False,
    ) -> tuple[ReplyOutcome, tuple[Downgrade, ...]]:
        """从回复正文里抽陈述、绑证据、重跑门禁（P5-R6 + P4-R5）。

        为什么放在管道**之后**：抽取需要回复正文，而正文是管道生成的。
        代价是门禁被判定两次（第一次用调用方给的 claims，第二次用抽出来的），
        但两次用的是**同一个** ``OutputPolicy``，规则只有一份。

        失败方向全部往"放行"一侧倒：
        * 没配抽取器 / 正文为空 / 明确不是自动回复 → 原样返回；
        * 抽取或核验出错 → 原样返回（等于没这层门禁），日志留痕；
        * 只有真的抽到 unsupported 陈述才拦。
        """
        draft = reply.draft
        if (
            self._claim_extractor is None
            or draft is None
            or draft.suppressed
            or reply.system_action
        ):
            return reply, ()
        if not draft.text.strip():
            return reply, ()
        if command.claims:
            # 调用方已经显式给了 claims（调试入口、或将来由上游核验过的路径），
            # 再抽一遍既多花一次调用，也会让两套 claim 打架。显式优先。
            return reply, ()

        # **工具结果也是证据**。她的回答常常来自本轮 who_is / person_facts：
        # 那些话是真的，来源是工具而不是消息或事实表，所以必须进池——
        # 否则"羊驼打王者、玩桌游"会被判无据，整条回复被删成一句系统话术。
        evidence = (
            *command.evidence,
            *(EvidenceItem(ref=ref, text=text) for ref, text in draft.tool_evidence),
        )
        if command.images:
            extraction = await self._claim_extractor.extract(
                reply_text=draft.text, evidence=evidence, images=command.images
            )
        else:
            extraction = await self._claim_extractor.extract(
                reply_text=draft.text, evidence=evidence
            )
        # 核验也是真实模型调用，用量必须并进来——否则成本核算会少算这一趟，
        # 而 "cost_micro_usd 系统性偏低" 正是 P4-R8 要防的那种账。
        reply = replace(
            reply, draft=replace(draft, usage=_merge_usage(draft.usage, extraction.usage))
        )
        draft = reply.draft
        assert draft is not None  # noqa: S101 - 上面刚构造出来

        if (require_verification or command.images) and extraction.error:
            LOGGER.warning(
                "claims.recovery_verification_failed",
                message_id=command.message.message_id,
                error=extraction.error,
            )
            return replace(
                reply,
                draft=replace(draft, suppressed=True, reason=UNSUPPORTED_CLAIMS_REASON),
            ), ()

        if not extraction.claims:
            return reply, ()

        trusted = {item.ref for item in evidence}
        verified = await verify_claims(
            extraction.claims,
            repository=repository,
            conversation_id=command.conversation_id,
            trusted_refs=trusted,
            requester=command.message.sender_channel_user_id,
            at=command.message.occurred_at,
            target_message_id=command.message.message_id,
        )
        policy = self._pipeline.evaluate_claims(
            claims=verified.claims, scope=command.scope, sensitivity=command.sensitivity
        )
        LOGGER.info(
            "claims.checked",
            conversation_id=command.conversation_id,
            message_id=command.message.message_id,
            claims=len(verified.claims),
            downgrades=[item.claim_id for item in verified.downgrades],
            untrusted_refs=list(extraction.dropped_refs),
            decision=policy.decision.value,
            reasons=list(policy.reasons),
        )
        if policy.allowed:
            return reply, verified.downgrades

        # 验不过的陈述：把**那几句**删掉，其余照发（P4-R5）。
        #
        # 为什么不整条拦下：抽查实测，6 条真实提问里有 1 条因为抽取器误判
        # 一句"你之前说过在学摄影"而整条被沉默——用户看到的是"它突然不理人"。
        # 而删掉那一句既满足了"不说没依据的话"，也保住了回复的其余部分。
        # 全删时标记 suppressed，必回路径随后最多恢复一次。
        target_ids = set(policy.redacted_claim_ids) | set(policy.blocked_claim_ids)
        offending = tuple(claim for claim in verified.claims if claim.claim_id in target_ids)
        LOGGER.warning(
            "claims.unsupported",
            conversation_id=command.conversation_id,
            message_id=command.message.message_id,
            claim_ids=[claim.claim_id for claim in offending],
            evidence_refs=[ref for claim in offending for ref in claim.evidence_refs],
        )
        text, removed = drop_claims(draft.text, offending)
        if removed and text:
            LOGGER.info(
                "claims.redacted",
                conversation_id=command.conversation_id,
                message_id=command.message.message_id,
                removed=list(removed),
            )
            return (
                replace(reply, draft=replace(draft, text=text, parts=())),
                verified.downgrades,
            )
        if removed and not text:
            return (
                replace(
                    reply,
                    draft=replace(
                        draft,
                        suppressed=True,
                        reason=UNSUPPORTED_CLAIMS_REASON,
                    ),
                ),
                verified.downgrades,
            )

        # 连句子都定位不到（陈述是整段/跨句）：只能整条不发。
        return (
            replace(
                reply,
                draft=replace(
                    draft,
                    suppressed=True,
                    reason=UNSUPPORTED_CLAIMS_REASON,
                ),
            ),
            verified.downgrades,
        )

    async def _recover_evidence_reply(
        self,
        command: ProduceResponseCommand,
        pipeline_command: ReplyPipelineCommand,
        reply: ReplyOutcome,
        *,
        repository: EvidenceRepository,
    ) -> tuple[ReplyOutcome, tuple[Downgrade, ...]]:
        draft = reply.draft
        if (
            draft is None
            or not draft.suppressed
            or draft.reason != UNSUPPORTED_CLAIMS_REASON
            or not reply.decision.should_reply
            or not reply.decision.reason.is_directed
            or reply.policy is None
            or not reply.policy.allowed
            or command.claims
            or reply.system_action
        ):
            return reply, ()

        LOGGER.warning(
            "claims.recovery_started",
            conversation_id=command.conversation_id,
            message_id=command.message.message_id,
        )
        regenerated = await self._pipeline.generate(
            replace(
                pipeline_command,
                extra_instruction="\n".join(
                    part
                    for part in (pipeline_command.extra_instruction, _EVIDENCE_REPAIR_INSTRUCTION)
                    if part
                ),
            ),
            decision=reply.decision,
        )
        downgrades: tuple[Downgrade, ...] = ()
        if isinstance(regenerated, Ok):
            recovered, downgrades = await self._verify_extracted_claims(
                command, regenerated.value, repository=repository, require_verification=True
            )
            if recovered.draft is not None:
                recovered_draft = replace(
                    recovered.draft,
                    usage=_merge_usage(draft.usage, recovered.draft.usage),
                    latency_ms=draft.latency_ms + recovered.draft.latency_ms,
                )
                recovered = replace(recovered, draft=recovered_draft)
                if recovered.sendable:
                    LOGGER.info("claims.recovered", message_id=command.message.message_id)
                    return replace(
                        recovered,
                        draft=replace(recovered_draft, reason=EVIDENCE_RECOVERED_REASON),
                    ), downgrades
                reply = recovered
                draft = recovered_draft
        else:
            LOGGER.warning(
                "claims.recovery_generation_failed",
                message_id=command.message.message_id,
                error=regenerated.error.code,
            )

        LOGGER.warning(
            "claims.recovery_fallback",
            conversation_id=command.conversation_id,
            message_id=command.message.message_id,
        )
        return replace(
            reply,
            draft=replace(
                draft,
                text=_EVIDENCE_FALLBACK,
                parts=(),
                suppressed=False,
                reason=EVIDENCE_FALLBACK_REASON,
                thought="",
                noticed="",
                feeling="neutral",
                truncated=False,
            ),
            system_action=True,
        ), downgrades

    async def abandon(
        self,
        command: ProduceResponseCommand,
        *,
        reason_code: str,
    ) -> None:
        """把一条消息标记为"已决策：放弃"，**不生成任何回复**。

        用途是切断重试风暴：生成失败若不可重试（例如模型输出不合 JSON 协议），
        再试一百次也是同样的结果，只会按秒级节奏反复烧模型调用。此时写一条
        ``no_reply`` 审计记录，``chat_actions`` 本身就是"这条我想过没有"的标记，
        消息随即不再被扫到。

        可重试的失败**不走这里**：上游抖动静默吞消息比多花几次调用糟糕得多。
        """
        try:
            async with self._uow_factory() as uow:
                await _fence_tasks(uow, command, self._clock.now())
                await uow.actions.record(
                    tenant_id=command.tenant_id,
                    conversation_id=command.conversation_id,
                    kind="no_reply",
                    occurred_at=self._clock.now(),
                    target_message_id=command.message.message_id,
                    reason_code=reason_code,
                )
                await _record_merged(uow, command, self._clock.now())
                await _finish_tasks(
                    uow,
                    command,
                    self._clock.now(),
                    failed=reason_code.startswith(
                        (
                            "generation_failed",
                            "forget_failed",
                            "commitment_failed",
                            "nudge_failed",
                            "admin_failed",
                        )
                    ),
                )
                with observe_span(
                    self._tracer,
                    "conversation.abandon_commit",
                    {
                        "message_id": command.message.message_id,
                        "conversation_id": command.conversation_id,
                        "reason_code": reason_code,
                    },
                ):
                    await uow.commit()
        except DomainError as error:
            # 连审计都写不进去只能交给上层日志，绝不能因此抛出去
            # ——否则调用方会以为"放弃"也失败了，可能触发另一轮重试。
            LOGGER.warning(
                "response.abandon_failed",
                message_id=command.message.message_id,
                error_code=error.code,
            )
            return


async def _fence_tasks(
    uow: ConversationUnitOfWork, command: ProduceResponseCommand, now: datetime
) -> None:
    if not command.task_leases:
        return
    covered = {
        command.message.message_id,
        *command.merged_message_ids,
        *command.overflow_message_ids,
    }
    if covered != {lease.task.source_message_id for lease in command.task_leases}:
        raise InvalidValueError("Task leases must cover exactly the decision batch")
    if len(command.task_leases) != len(covered) or any(
        lease.task.tenant_id != command.tenant_id
        or lease.task.conversation_id != command.conversation_id
        or lease.task.pool != "chat"
        for lease in command.task_leases
    ):
        raise InvalidValueError("Task lease scope does not match the decision")
    for lease in command.task_leases:
        await uow.tasks.fence(lease, now=now)


async def _finish_tasks(
    uow: ConversationUnitOfWork,
    command: ProduceResponseCommand,
    now: datetime,
    *,
    failed: bool = False,
) -> None:
    for lease in command.task_leases:
        if not failed:
            available_at = now
            await uow.tasks.register(
                TaskSpec(
                    task_id=str(uuid4()),
                    tenant_id=lease.task.tenant_id,
                    conversation_id=lease.task.conversation_id,
                    source_message_id=lease.task.source_message_id,
                    task_kind=(
                        "observe_turn"
                        if lease.task.source_message_id == command.message.message_id
                        else "observe_message"
                    ),
                    pool="enhancement",
                    input_version=1,
                    occurred_at=lease.task.occurred_at,
                    channel_sequence=lease.task.channel_sequence,
                    available_at=available_at,
                    deadline_at=max(
                        lease.task.deadline_at,
                        available_at + timedelta(days=1),
                    ),
                    max_attempts=ENHANCEMENT_MAX_ATTEMPTS,
                )
            )
        await uow.tasks.finish(
            lease,
            now=now,
            state=TaskState.FAILED if failed else TaskState.COMPLETED,
            reason="generation_failed" if failed else "completed",
        )


async def _record_thought(
    uow: ConversationUnitOfWork,
    command: ProduceResponseCommand,
    reply: ReplyOutcome,
    now: datetime,
) -> None:
    """只保存有内容的内心独白。"""
    draft = reply.draft
    if draft is None or not draft.thought.strip():
        return
    await uow.thoughts.record(
        tenant_id=command.tenant_id,
        conversation_id=command.conversation_id,
        message_id=reply.decision.message_id,
        thought=draft.thought.strip(),
        appraisal=draft.feeling or "neutral",
        occurred_at=now,
    )


async def _load_state_and_budget(
    uow: ConversationUnitOfWork, command: ProduceResponseCommand, now: datetime
) -> tuple[ConversationState, bool, AutonomyBudget]:
    loaded_state = await uow.states.load(command.conversation_id)
    state = loaded_state if loaded_state is not None else ConversationState()

    loaded_budget = await uow.budgets.get(command.conversation_id)
    if loaded_budget is not None:
        # 读出来就要回血。``spend`` 是唯一调 ``refill`` 的地方，而 ``spend``
        # 只在"真发出去"之后才执行：能量一旦掉到 ``base_cost`` 以下，
        # ``can_afford`` 恒为 False → 永远走不到 ``spend`` → 永远不回血，
        # 这个会话就此永久闭麦。2026-11-16 真机实测私聊卡在 energy=2，
        # 之后每条消息都是 ``budget_exhausted``，连图都不回。
        # 回血是纯函数，这里算完不回写：真发出去时 ``spend`` 会把完整状态落库。
        return state, False, loaded_budget.refill(now)
    return state, True, AutonomyBudget.full(now, command.budget_rules)


async def _advance(
    uow: ConversationUnitOfWork,
    command: ProduceResponseCommand,
    state: ConversationState,
    budget: AutonomyBudget,
    reply: ReplyOutcome,
    now: datetime,
) -> None:
    """扣预算 + 推进 World State。只有真发出去时才调用。"""
    await uow.budgets.save(
        command.conversation_id,
        command.tenant_id,
        budget.spend(reply.decision.estimated_cost, now=now),
    )
    answered_message_ids = set(command.merged_message_ids)
    if (
        command.conversation_segments_enabled
        and not command.signal.nudged
        and not command.forced_reply
    ):
        # 这里要的是"这条回复实际答掉了哪些提问"，所以直接看原表而不是
        # ``active_pending_questions``——后者已经按"是否被用掉"过滤，
        # 用它会让被用掉的义务永远留在状态里（虽然已失效，但会占上限）。
        answered_message_ids.update(
            question.message_id
            for question in state.pending_questions
            if question.channel_user_id == command.message.sender_channel_user_id
            and question.asked_at <= command.message.occurred_at
        )
    updated = reduce(
        state,
        AgentActed(
            kind="reply",
            occurred_at=now,
            target_message_id=reply.decision.message_id,
            answered_message_ids=tuple(sorted(answered_message_ids)),
        ),
    )
    await uow.states.save(command.conversation_id, updated)


def _merge_usage(base: LlmUsage, extra: LlmUsage) -> LlmUsage:
    """把两趟调用的用量并成一条。

    ``audit.model_calls`` 目前按"每次决策一条"组织，所以两次调用（生成 + 核验）
    合成一条记录。代价是看不出各自占多少，好处是**总成本与 token 数是对的**——
    记账宁可粗一点，也不能少记。
    """
    return LlmUsage(
        input_tokens=base.input_tokens + extra.input_tokens,
        cached_tokens=base.cached_tokens + extra.cached_tokens,
        output_tokens=base.output_tokens + extra.output_tokens,
    )


def _voice_modality(command: ProduceResponseCommand, *, agent_display_name: str) -> str:
    mode = command.voice_modality
    if mode is None:
        mode = message_voice_modality(
            command.signal.text,
            channel_type=command.channel_type,
            is_direct=command.signal.is_direct_message,
            mentioned=command.signal.mentioned,
            agent_display_name=agent_display_name,
        )
    if mode == "voice" and (not command.signal.is_hard_directed or command.signal.mentions_other):
        return ""
    return mode


def _remove_voice_denial(reply: ReplyOutcome, *, requested: bool) -> ReplyOutcome:
    draft = reply.draft
    if draft is None or not draft.text.strip():
        return reply
    original = draft.parts or (draft.text,)
    kept = []
    for part in original:
        clauses = _VOICE_CLAUSE_END.split(part)
        remaining = "".join(
            clause
            for clause in clauses
            if not _VOICE_DENIAL_CLAUSE.fullmatch(clause.strip(" ，,。！!？?；;"))
        ).strip()
        if remaining:
            kept.append(remaining)
    if tuple(kept) == original:
        return reply
    text = "\n".join(kept) or (
        "可以呀，我试着说一句给你听。" if requested else "可以呀，想听就点我回条语音。"
    )
    return replace(reply, draft=replace(draft, text=text, parts=tuple(kept) if draft.parts else ()))


def _spoken_reply(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "".join(
        line if index == len(lines) - 1 or line[-1] in "。？！，、,.?!；;…" else line + "。"
        for index, line in enumerate(lines)
    )


def _assemble(
    command: ProduceResponseCommand,
    reply: ReplyOutcome,
    now: datetime,
    *,
    voice: dict[str, str] | None = None,
) -> CanonicalResponse:
    draft = reply.draft
    text = "" if draft is None else draft.text
    return build_response(
        outcome=reply,
        context=ResponseContext(
            tenant_id=command.tenant_id,
            workspace_id=command.workspace_id,
            conversation_id=command.conversation_id,
            scope=command.scope,
            created_at=now,
            idempotency_key=build_idempotency_key(
                conversation_id=command.conversation_id,
                reply_to_message_id=reply.decision.message_id,
                text=text,
            ),
            channel_type=command.channel_type,
            channel_instance_id=command.channel_instance_id,
            max_chars=command.max_chars,
            # 引用只在群里成立：一对一发"引用"像在抬杠，而且没有歧义需要消除。
            quote=bool(draft is not None and draft.quote and not command.signal.is_direct_message),
            quote_target_text=command.signal.text or "",
            # 真 @ 只在群里成立，且只有模型明确点了名、名字又在名单里时才带出去。
            mentions=(
                ((draft.mention_channel_user_id, draft.mention_display_name),)
                if draft is not None
                and draft.mention_channel_user_id
                and not command.signal.is_direct_message
                else ()
            ),
            voice=voice,
            memory_source_fence_required=command.memory_source_fence_required,
            memory_source_refs=tuple(
                dict.fromkeys(
                    (
                        *command.memory_source_refs,
                        *(
                            item.ref
                            for item in command.evidence
                            if item.ref.startswith(("msg:", "fact:", "episode:"))
                        ),
                    )
                )
            ),
        ),
        usage=None if draft is None else draft.usage,
        latency_ms=0 if draft is None else draft.latency_ms,
        model=DEFAULT_MODEL if draft is None else draft.model,
    )


async def _record_merged(
    uow: ConversationUnitOfWork, command: ProduceResponseCommand, now: datetime
) -> None:
    """给「同批但不需要单独回复」的消息留痕（W5 消息聚合）。

    没有这一步，那些消息会一直停在 pending：``find_pending`` 的反连接只问
    "有没有 ``chat_actions`` 行"，不看 ``kind``。合并之后它们的行由这一条回复
    代写——这也正是"一次决策覆盖多条消息"在审计上的表达。

    只写 ``merged``，绝不写 ``reply``：配额按 ``kind='reply'`` 计数，给每条都写
    ``reply`` 会让"合并 5 条"被记成消耗 5 次，等于把配额白缩 5 倍。
    """
    primary = command.message.message_id
    for message_id in command.merged_message_ids:
        await uow.actions.record(
            tenant_id=command.tenant_id,
            conversation_id=command.conversation_id,
            kind="merged",
            occurred_at=now,
            target_message_id=message_id,
            reason_code=f"{MERGED_REASON_PREFIX}{primary}",
        )
    for message_id in command.overflow_message_ids:
        await uow.actions.record(
            tenant_id=command.tenant_id,
            conversation_id=command.conversation_id,
            kind="merged",
            occurred_at=now,
            target_message_id=message_id,
            reason_code=MERGED_OVERFLOW_REASON,
        )


def reason_code(reply: ReplyOutcome) -> str:
    """审计码。**必须是可统计的机器码，不含任何自由文本。**

    三种"没发出去"必须能在审计里区分开：

    * ``decision.reason`` —— 规则判定不该回（``no_signal`` / ``cooldown`` …）
    * ``model_suppressed`` —— 规则说该回，模型自己不想说
    * ``output_policy_blocked:<r>`` —— 规则说该回、模型也说了，但门禁拦下

    第三种最危险：如果只记 ``decision.reason``，事后看到的是一条
    "决定回复却没回复"的矛盾记录，根本查不出是证据不足被拦的。

    ``output_policy_blocked`` 后缀保留，因为它是**闭集**（``OutputPolicy``
    的判定原因），仍然可以 ``GROUP BY``。而 ``model_suppressed`` 的后缀是
    模型自由发挥的一句话（实测形如"纯寒暄，无工作技术内容，不值得回复"），
    塞进审计码会让这张表既不能聚合也不能约束长度——那段话改由
    ``model_reason`` 字段承载，见 ``suppression_reason``。
    """
    if not reply.decision.should_reply:
        return reply.decision.reason.value
    if (
        reply.draft is not None
        and reply.sendable
        and reply.draft.reason
        in {EVIDENCE_RECOVERED_REASON, EVIDENCE_FALLBACK_REASON, "media_unavailable"}
    ):
        return reply.draft.reason
    if reply.draft is not None and reply.draft.suppressed:
        # 「抽出来的陈述验不过被拦」和「模型自己不想说」必须分开记。
        # 混成同一个码会让人以为模型在装死，而实际是门禁拦的——
        # 两者排查方向完全相反。
        if reply.draft.reason == UNSUPPORTED_CLAIMS_REASON:
            return f"output_policy_blocked:{UNSUPPORTED_CLAIMS_REASON}"
        return "model_suppressed"
    if reply.policy is not None and not reply.policy.allowed:
        reasons = ",".join(reply.policy.reasons) or reply.policy.decision.value
        return f"output_policy_blocked:{reasons}"
    return reply.decision.reason.value


def _shadow_note(reply: ReplyOutcome) -> str:
    """把"她本来打算说的那句话"存进 ``model_reason``。

    这个字段本来是给"模型自己拒说的理由"用的自由文本，影子记录借它一用：
    存的是自由文本、不需要聚合、事后要能读，性质一致。**理由码
    （``reason_code``）仍然严格是闭集机器码**，两者不能混。
    """
    text = reply.draft.text if reply.draft is not None else ""
    return f"would_say: {text}"


def suppression_reason(reply: ReplyOutcome) -> str | None:
    """模型自己拒说时的原话，供 ``chat_actions.model_reason`` 存档。

    只对 ``model_suppressed`` 有值。分离它的意义在于：审计码要能
    ``GROUP BY``（所以是闭集），而模型给的理由要能读（所以是自由文本），
    两者塞进同一个字段会导致前者被自由文本污染。
    """
    if reply.decision.should_reply and reply.draft is not None and reply.draft.suppressed:
        return reply.draft.reason or None
    return None
