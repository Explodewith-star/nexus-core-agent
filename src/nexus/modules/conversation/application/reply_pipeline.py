"""回复流水线：决策 → 生成 → 输出门禁。

这是《开发设计思路》7.1「先决策，后生成」的完整落地形态，也是 2.4
「读取权限与披露权限分离」的接入点。

三条不可违反的顺序约束：

1. **决策在前面**：判定不回复时**一次模型都不调用**（省钱，也省得模型
   自己去"决定要不要说"）；
2. **模型主动沉默优先**：``should_send=false`` 时不做披露校验，因为没有内容要发；
3. **门禁在最后**：任何 claim 无法追溯证据、或敏感性越界，都不得发送。

``ReplyOutcome.sendable`` 是唯一的"到底能不能发"的判据，
调用方不应自己组合字段判断。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime

from nexus.modules.conversation.application.images import IMAGE_NOTICE_GAP, IMAGE_UNAVAILABLE_REPLY
from nexus.modules.conversation.application.memory_tools import ToolContext
from nexus.modules.conversation.application.prompt import StableBlocks
from nexus.modules.conversation.application.reply import (
    GenerateReplyCommand,
    ReplyDraft,
    ReplyGenerator,
)
from nexus.modules.conversation.domain.autonomy import AutonomyBudget
from nexus.modules.conversation.domain.output_policy import (
    Claim,
    DisclosureScope,
    OutputPolicy,
    OutputPolicyDecision,
    claims_game_participation,
)
from nexus.modules.conversation.domain.participation import (
    ParticipationDecision,
    ParticipationPolicy,
    ParticipationReason,
    ParticipationSignal,
    TurnContext,
)
from nexus.modules.conversation.domain.send_quota import SendQuotaDecision
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.shared.application.llm import LlmImage, LlmUsage
from nexus.shared.application.result import Ok, Result
from nexus.shared.domain.errors import DomainError
from nexus.shared.domain.sensitivity import Sensitivity

GAME_CAPABILITY_BLOCKED = "game_capability_blocked"
GAME_CAPABILITY_FALLBACK = "game_capability_fallback"


@dataclass(frozen=True, kw_only=True)
class ReplyPipelineCommand:
    images: tuple[LlmImage, ...] = ()
    image_error: str = ""
    media_note: str = ""
    """部分媒体没读到时追加给模型的一段提示；与 ``image_error`` 互斥：
    后者表示整轮无可用图片、直接回错误话术。"""
    conversation_id: str
    message: IncomingMessage
    signal: ParticipationSignal
    state: ConversationState
    budget: AutonomyBudget
    stable: StableBlocks
    scope: DisclosureScope
    sensitivity: Sensitivity
    now: datetime
    memory: str = ""
    recent_messages: str = ""
    recalled_messages: str = ""
    forced_reply: str = ""
    """系统模板回复。非空时跳过参与决策与模型生成，但**仍写 chat_actions 与
    outbox**——否则这条消息会被当成"没处理过"反复重扫，而
    「`chat_actions` 兼作决策标记」是自动回复桥接的前提。
    """
    claims: tuple[Claim, ...] = ()
    quota: SendQuotaDecision | None = None
    """发送配额结论。``None`` 表示不检查（调试入口与既有测试的默认路径）。"""
    max_chars: int | None = None
    """本条消息的字数上限，透传给生成器。``None`` 用生成器默认值。

    必须逐条传：生成器是长生命周期单例，把上限固定在它身上会导致
    "响应里声明的 max_chars" 与实际截断长度不一致（曾经就是 400 vs 200）。
    """
    addressed_to: str = ""
    """当前发言人在历史里的称呼（``成员2`` / ``对方``）。空串表示不标。"""
    batch_size: int = 1
    """这批一共几条消息（W5 消息聚合）。>1 时 Prompt 要求"一起回一条，别逐条回"。"""
    tool_context: ToolContext | None = None
    """非 ``None`` 时这一轮开放记忆查询工具（G1）。

    它携带可见范围（私聊/群聊、发言人、会话）；越权保护在执行器里，不在提示词里。
    """
    quoted: str = ""
    """他这次**引用**的那段内容。与 ``signal.text`` 分开，原因见
    ``ProduceResponseCommand.quoted``。"""
    mention_candidates: tuple[tuple[str, str], ...] = ()
    """这个会话里可以真 @ 的人，``(显示名, channel_user_id)``。

    空 = 不给 @ 能力（见 ``GenerateReplyCommand.mention_candidates``）。
    """
    mind: str = ""
    """此刻的状态文本（时段 / 心情 / 熟络 / 反思 / 表达策略）。空串表示不注入。"""
    preference: str = ""
    """这条消息命中了她哪条口味、她会怎么反应。空串表示没命中。"""
    extra_instruction: str = ""
    """追加到「本轮要求」末尾的一段话（P5 的主动开口用它说明"为什么现在说话"）。"""
    collect_thought: bool = False
    """是否要求模型产出 ``thought`` / ``feeling``。由组合根按 ``mind_enabled`` 决定。

    默认 ``False``：HTTP 调试入口这类不经心智模型的调用方保持原来的输出契约。
    """
    partner: str = ""
    """本轮对端的可信角色上下文，位于动态 Prompt 段。"""
    turn: TurnContext | None = None
    """这个会话里"上一轮是谁在跟她说"。对话延续判定要它（第二阶段）。"""
    stonewalled: bool = False
    """对这个人是否处于"暂时不理"窗口。**只拦非硬指向的消息**。"""
    hostility: int = 0
    """极端言行命中条数。≥2 直接进入冷落，不依赖情绪数值。"""


@dataclass(frozen=True, kw_only=True)
class ReplyOutcome:
    decision: ParticipationDecision
    draft: ReplyDraft | None = None
    policy: OutputPolicyDecision | None = None
    claims: tuple[Claim, ...] = ()
    system_action: bool = False
    """本条回复是**系统动作**（遗忘确认、执行结果），不是模型判断。

    审计码要能区分这两类：``system_action`` 说明"这句话是我们主动说的"，
    否则事后看到 ``direct_message`` 会以为是模型决定要回。
    """

    @property
    def sendable(self) -> bool:
        """唯一的发送判据。

        **系统模板回复不要求 ``policy``**：门禁校验的是"模型有没有编造事实"，
        而 ``system_action`` 的正文是我们自己写死的文案（遗忘确认、拍一拍短回应），
        不含任何事实陈述。第一版这里无条件要求 `policy is not None`，
        于是**所有 forced reply 都发不出去**——真机上表现为"拍了三次一次没理"、
        "问要不要删，它答应了但从来没问出口"，而日志里明明记着 `nudge_reply`。
        """
        if not self.decision.should_reply:
            return False
        if self.draft is None or self.draft.suppressed:
            return False
        if self.system_action:
            return True
        return self.policy is not None and self.policy.allowed


class ReplyPipeline:
    def __init__(
        self,
        *,
        participation: ParticipationPolicy,
        generator: ReplyGenerator,
        output_policy: OutputPolicy,
        think_delay: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._participation = participation
        self._generator = generator
        self._output_policy = output_policy
        #: 拟人延迟，**只在"确定要说话"之后才付**。
        #:
        #: 它模拟的是"看到消息、读一下、想一想再回"，只有真的要开口时才有观察者。
        #: 2026-11-20 实测：群聊 46 分钟里 239 次决策有 122 条是明确不讲话的，
        #: 每条仍在拟人延迟上白等 2~8 秒、占着单会话串行 lane，把后面 @ 她的
        #: 消息压到 4~9 分钟之后才轮到——"一直往上回历史消息"就是这么来的。
        #: 放在 worker 开头（旧位置）意味着"决定不接"也要等延迟，而那段延迟
        #: 在用户侧完全不可见。
        self._think_delay = think_delay
        #: 每个会话上次说"这张图我看不到"的时间（见 ``_image_notice``）。
        #: 进程内即可：它的作用是"别复读"，重启后最多多说一次。
        self._image_notice_at: dict[str, datetime] = {}

    def evaluate_claims(
        self,
        *,
        claims: tuple[Claim, ...],
        scope: DisclosureScope,
        sensitivity: Sensitivity,
    ) -> OutputPolicyDecision:
        """只跑门禁那一步。

        给"回复已经生成、之后才拿到陈述核验结果"的场景用（P5-R6 的自动抽取）。
        暴露成方法而不是让调用方自己 new 一个 ``OutputPolicy``：判定规则只能
        有一份，两处各建一个迟早会漂。
        """
        return self._output_policy.evaluate(claims=claims, scope=scope, sensitivity=sensitivity)

    async def run(self, command: ReplyPipelineCommand) -> Result[ReplyOutcome, DomainError]:
        if command.forced_reply:
            return Ok(_forced_outcome(command))

        decision = self._participation.decide(
            command.signal,
            command.state,
            command.budget,
            command.now,
            quota=command.quota,
            turn=command.turn,
            stonewalled=command.stonewalled,
            hostility=command.hostility,
        )
        if not decision.should_reply:
            return Ok(ReplyOutcome(decision=decision))

        # 只有真的要开口时才付拟人延迟：这一轮没人在等那句"不回复"。
        if self._think_delay is not None:
            await self._think_delay()

        # 只有"整轮一张都读不到"才跳过模型。部分失败已降级成 media_note
        # （见 load_images），同批里读成功的图必须照常交给模型。
        if command.image_error and not command.images:
            notice = self._image_notice(command.conversation_id, now=command.now)
            if notice is None:
                # 六小时内已经说过一次：不重复说同一句话，但**必须留痕**
                # （chat_actions 靠 tick 的 reason 记账）。
                return Ok(
                    ReplyOutcome(
                        decision=replace(
                            decision,
                            should_reply=False,
                            reason=ParticipationReason.NO_SIGNAL,
                        )
                    )
                )
            outcome = _forced_outcome(replace(command, forced_reply=notice))
            return Ok(
                replace(
                    outcome,
                    decision=decision,
                    draft=replace(outcome.draft, reason="media_unavailable")
                    if outcome.draft is not None
                    else None,
                )
            )

        return await self.generate(command, decision=decision)

    def _image_notice(self, conversation_id: str, *, now: datetime) -> str | None:
        """读图失败时**对用户说的那句话**（六小时内只说一次）。

        返回 ``None`` = 这个会话刚说过，这次不重复。
        """
        last = self._image_notice_at.get(conversation_id)
        if last is not None and now - last < IMAGE_NOTICE_GAP:
            return None
        self._image_notice_at[conversation_id] = now
        return IMAGE_UNAVAILABLE_REPLY

    async def generate(
        self, command: ReplyPipelineCommand, *, decision: ParticipationDecision
    ) -> Result[ReplyOutcome, DomainError]:
        """Generate against an existing decision without re-running participation."""
        generated = await self._generator.generate(
            GenerateReplyCommand(
                conversation_id=command.conversation_id,
                images=command.images,
                message=command.message,
                decision=decision,
                stable=command.stable,
                message_text=command.signal.text,
                memory=command.memory,
                recent_messages=command.recent_messages,
                recalled_messages=command.recalled_messages,
                max_chars=command.max_chars,
                addressed_to=command.addressed_to,
                batch_size=command.batch_size,
                quoted=command.quoted,
                mention_candidates=command.mention_candidates,
                tool_context=command.tool_context,
                mind=command.mind,
                partner=command.partner,
                preference=command.preference,
                extra_instruction=command.extra_instruction,
                collect_thought=command.collect_thought,
            )
        )
        if not isinstance(generated, Ok):
            return generated

        draft = generated.value
        if draft.suppressed:
            return Ok(ReplyOutcome(decision=decision, draft=draft, claims=command.claims))

        policy = self._output_policy.evaluate(
            claims=command.claims,
            scope=command.scope,
            sensitivity=command.sensitivity,
        )
        if policy.allowed and claims_game_participation(
            draft.text, replying_to=command.signal.text
        ):
            if command.signal.is_hard_directed:
                fallback = "我上不了号，可以聊玩法。"
                draft = ReplyDraft(
                    text=fallback[: command.max_chars],
                    model=draft.model,
                    usage=draft.usage,
                    latency_ms=draft.latency_ms,
                    reason=GAME_CAPABILITY_FALLBACK,
                    tool_calls=draft.tool_calls,
                )
            else:
                draft = replace(draft, suppressed=True, reason=GAME_CAPABILITY_BLOCKED)
        return Ok(
            ReplyOutcome(
                decision=decision,
                draft=draft,
                policy=policy,
                claims=command.claims,
            )
        )


def _forced_outcome(command: ReplyPipelineCommand) -> ReplyOutcome:
    """系统模板回复：跳过参与决策、跳过模型、跳过门禁。

    为什么连门禁也跳过：门禁校验的是"模型有没有编造事实"，而这段文案是
    我们自己写的固定文本，不含任何事实陈述。走一遍只会因为
    ``claims`` 为空而被误拦。

    但 ``chat_actions`` 与 outbox 仍会照常写——见 ``ProduceResponseHandler``。
    """
    decision = ParticipationDecision(
        should_reply=True,
        reason=ParticipationReason.DIRECT_MESSAGE,
        message_id=command.message.message_id,
        estimated_cost=0,
        confidence=1.0,
    )
    draft = ReplyDraft(
        text=command.forced_reply,
        model="system",
        usage=LlmUsage(),
        latency_ms=0,
    )
    return ReplyOutcome(decision=decision, draft=draft, system_action=True)
