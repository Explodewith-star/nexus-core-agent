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

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from nexus.contracts.canonical_response import CanonicalResponse
from nexus.modules.conversation.application.evidence import Downgrade, verify_claims
from nexus.modules.conversation.application.ports import (
    ConversationUnitOfWork,
    OutboxMessage,
)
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
from nexus.modules.conversation.domain.autonomy import AutonomyBudget, AutonomyRules
from nexus.modules.conversation.domain.output_policy import Claim, DisclosureScope
from nexus.modules.conversation.domain.participation import ParticipationSignal
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.modules.conversation.domain.world_state import (
    AgentActed,
    ConversationState,
    reduce,
)
from nexus.shared.application.clock import Clock
from nexus.shared.application.result import Err, Ok, Result
from nexus.shared.domain.errors import DomainError
from nexus.shared.domain.sensitivity import Sensitivity

DEFAULT_MODEL = "deepseek-flash"


@dataclass(frozen=True, kw_only=True)
class ProduceResponseCommand:
    """一次"对这条消息要不要回、回什么"的请求。

    ``signal`` 由调用方（渠道适配器）构造：是否私聊、是否被 @、是否引用
    Agent 的消息，这些只有渠道侧知道，不能靠文本猜。
    """

    tenant_id: str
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
    budget_rules: AutonomyRules | None = None
    max_chars: int = 200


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
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._pipeline = pipeline

    async def handle(
        self, command: ProduceResponseCommand
    ) -> Result[ProduceResponseResult, DomainError]:
        now = self._clock.now()
        downgrades: tuple[Downgrade, ...] = ()
        try:
            async with self._uow_factory() as uow:
                state, budget_created, budget = await _load_state_and_budget(uow, command, now)

                verified = await verify_claims(
                    command.claims,
                    repository=uow.evidence,
                    conversation_id=command.conversation_id,
                )
                downgrades = verified.downgrades

                outcome = await self._pipeline.run(
                    ReplyPipelineCommand(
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
                        forced_reply=command.forced_reply,
                        claims=verified.claims,
                        max_chars=command.max_chars,
                    )
                )
                if not isinstance(outcome, Ok):
                    return outcome

                reply = outcome.value
                response = _assemble(command, reply, now)
                sendable = reply.sendable

                if sendable:
                    await _advance(uow, command, state, budget, reply, now)

                await uow.actions.record(
                    tenant_id=command.tenant_id,
                    conversation_id=command.conversation_id,
                    kind="reply" if sendable else "no_reply",
                    occurred_at=now,
                    target_message_id=reply.decision.message_id,
                    reason_code=reason_code(reply),
                    model_reason=suppression_reason(reply),
                    cost_micro_usd=total_cost_micro_usd(
                        response.audit.model_dump() if response.audit is not None else {}
                    ),
                )

                if sendable:
                    await uow.outbox.add(
                        OutboxMessage(
                            aggregate_type="conversation",
                            aggregate_id=command.conversation_id,
                            event_type="response.ready",
                            payload=response.model_dump(mode="json"),
                        )
                    )

                await uow.commit()
        except DomainError as error:
            return Err(error)

        return Ok(
            ProduceResponseResult(
                outcome=reply,
                response=response.model_dump(mode="json"),
                sendable=sendable,
                budget_created=budget_created,
                downgrades=downgrades,
            )
        )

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
                await uow.actions.record(
                    tenant_id=command.tenant_id,
                    conversation_id=command.conversation_id,
                    kind="no_reply",
                    occurred_at=self._clock.now(),
                    target_message_id=command.message.message_id,
                    reason_code=reason_code,
                )
                await uow.commit()
        except DomainError:
            # 连审计都写不进去只能交给上层日志，绝不能因此抛出去
            # ——否则调用方会以为"放弃"也失败了，可能触发另一轮重试。
            return


async def _load_state_and_budget(
    uow: ConversationUnitOfWork, command: ProduceResponseCommand, now: datetime
) -> tuple[ConversationState, bool, AutonomyBudget]:
    loaded_state = await uow.states.load(command.conversation_id)
    state = loaded_state if loaded_state is not None else ConversationState()

    loaded_budget = await uow.budgets.get(command.conversation_id)
    if loaded_budget is not None:
        return state, False, loaded_budget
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
    await uow.states.save(
        command.conversation_id,
        reduce(
            state,
            AgentActed(
                kind="reply",
                occurred_at=now,
                target_message_id=reply.decision.message_id,
            ),
        ),
    )


def _assemble(
    command: ProduceResponseCommand, reply: ReplyOutcome, now: datetime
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
        ),
        usage=None if draft is None else draft.usage,
        latency_ms=0 if draft is None else draft.latency_ms,
        model=DEFAULT_MODEL if draft is None else draft.model,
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
    if reply.draft is not None and reply.draft.suppressed:
        return "model_suppressed"
    if reply.policy is not None and not reply.policy.allowed:
        reasons = ",".join(reply.policy.reasons) or reply.policy.decision.value
        return f"output_policy_blocked:{reasons}"
    return reply.decision.reason.value


def suppression_reason(reply: ReplyOutcome) -> str | None:
    """模型自己拒说时的原话，供 ``chat_actions.model_reason`` 存档。

    只对 ``model_suppressed`` 有值。分离它的意义在于：审计码要能
    ``GROUP BY``（所以是闭集），而模型给的理由要能读（所以是自由文本），
    两者塞进同一个字段会导致前者被自由文本污染。
    """
    if reply.decision.should_reply and reply.draft is not None and reply.draft.suppressed:
        return reply.draft.reason or None
    return None
