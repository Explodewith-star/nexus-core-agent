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

from dataclasses import dataclass
from datetime import datetime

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
)
from nexus.modules.conversation.domain.participation import (
    ParticipationDecision,
    ParticipationPolicy,
    ParticipationSignal,
)
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.shared.application.result import Ok, Result
from nexus.shared.domain.errors import DomainError
from nexus.shared.domain.sensitivity import Sensitivity


@dataclass(frozen=True, kw_only=True)
class ReplyPipelineCommand:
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
    claims: tuple[Claim, ...] = ()
    max_chars: int | None = None
    """本条消息的字数上限，透传给生成器。``None`` 用生成器默认值。

    必须逐条传：生成器是长生命周期单例，把上限固定在它身上会导致
    "响应里声明的 max_chars" 与实际截断长度不一致（曾经就是 400 vs 200）。
    """


@dataclass(frozen=True, kw_only=True)
class ReplyOutcome:
    decision: ParticipationDecision
    draft: ReplyDraft | None = None
    policy: OutputPolicyDecision | None = None
    claims: tuple[Claim, ...] = ()

    @property
    def sendable(self) -> bool:
        """唯一的发送判据。"""
        if not self.decision.should_reply:
            return False
        if self.draft is None or self.draft.suppressed:
            return False
        return self.policy is not None and self.policy.allowed


class ReplyPipeline:
    def __init__(
        self,
        *,
        participation: ParticipationPolicy,
        generator: ReplyGenerator,
        output_policy: OutputPolicy,
    ) -> None:
        self._participation = participation
        self._generator = generator
        self._output_policy = output_policy

    async def run(self, command: ReplyPipelineCommand) -> Result[ReplyOutcome, DomainError]:
        decision = self._participation.decide(
            command.signal, command.state, command.budget, command.now
        )
        if not decision.should_reply:
            return Ok(ReplyOutcome(decision=decision))

        generated = await self._generator.generate(
            GenerateReplyCommand(
                conversation_id=command.conversation_id,
                message=command.message,
                decision=decision,
                stable=command.stable,
                message_text=command.signal.text,
                memory=command.memory,
                recent_messages=command.recent_messages,
                recalled_messages=command.recalled_messages,
                max_chars=command.max_chars,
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
        return Ok(
            ReplyOutcome(
                decision=decision,
                draft=draft,
                policy=policy,
                claims=command.claims,
            )
        )
