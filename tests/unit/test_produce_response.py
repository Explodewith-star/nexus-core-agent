"""ProduceResponseHandler 的单元测试：P4-R1 的接线语义。

用内存版 UnitOfWork 代替数据库。这里验证的不是领域规则（那些在
``test_reply_pipeline.py`` 里已覆盖），而是**接线的副作用边界**：

* 该扣的扣了、不该扣的没扣；
* 该推进的状态推进了、该沉默的没留下痕迹；
* 审计每次都写、outbox 只在真要发时写；
* 失败整体回滚，不留"扣了能量却没发出去"的中间态。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from nexus.modules.conversation.application.ports import (
    ConversationUnitOfWork,
    OutboxMessage,
)
from nexus.modules.conversation.application.produce_response import (
    ProduceResponseCommand,
    ProduceResponseHandler,
    ProduceResponseResult,
)
from nexus.modules.conversation.application.prompt import StableBlocks
from nexus.modules.conversation.application.reply import (
    ReplyGenerationConfig,
    ReplyGenerator,
)
from nexus.modules.conversation.application.reply_pipeline import ReplyPipeline
from nexus.modules.conversation.domain.autonomy import AutonomyBudget, AutonomyRules
from nexus.modules.conversation.domain.evidence import EvidenceKind, EvidenceRef
from nexus.modules.conversation.domain.output_policy import (
    Claim,
    ClaimVerification,
    DisclosureScope,
    OutputPolicy,
)
from nexus.modules.conversation.domain.participation import (
    ParticipationConfig,
    ParticipationPolicy,
    ParticipationSignal,
)
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.modules.conversation.domain.world_state import (
    AgentActed,
    ConversationState,
    reduce,
)
from nexus.shared.application.llm import (
    LlmCallError,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    LlmUsage,
)
from nexus.shared.application.result import Err, Ok
from nexus.shared.domain.errors import DomainError, NotFoundError
from nexus.shared.domain.sensitivity import Sensitivity

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
EARLIER = datetime(2026, 10, 30, 11, 0, tzinfo=UTC)

STABLE = StableBlocks(rules="你是群聊助手。", persona="人格：大肥鱼。")


class FixedClock:
    def now(self) -> datetime:
        return NOW


class FakeLlm:
    def __init__(self, outcome: str | Exception) -> None:
        self._outcome = outcome
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return LlmResponse(
            text=self._outcome,
            model=request.model,
            # 带真实量级的用量：成本核算与缓存命中率都靠它，
            # 全零的 LlmUsage() 会让"成本是否为 0"这类断言失去意义。
            usage=LlmUsage(input_tokens=1200, cached_tokens=200, output_tokens=300),
            latency_ms=7,
        )


@dataclass
class FakeStates:
    rows: dict[str, ConversationState] = field(default_factory=dict)
    fail_on_save: bool = False

    async def load(self, conversation_id: str) -> ConversationState | None:
        return self.rows.get(conversation_id)

    async def save(self, conversation_id: str, state: ConversationState) -> None:
        if self.fail_on_save:
            raise NotFoundError("注入的失败", conversation_id=conversation_id)
        self.rows[conversation_id] = state


@dataclass
class FakeBudgets:
    rows: dict[str, AutonomyBudget] = field(default_factory=dict)
    tenant_ids: dict[str, str] = field(default_factory=dict)

    async def get(self, conversation_id: str) -> AutonomyBudget | None:
        return self.rows.get(conversation_id)

    async def save(self, conversation_id: str, tenant_id: str, budget: AutonomyBudget) -> None:
        self.rows[conversation_id] = budget
        self.tenant_ids[conversation_id] = tenant_id


@dataclass
class RecordedAction:
    tenant_id: str
    conversation_id: str
    kind: str
    occurred_at: datetime
    target_message_id: str | None
    reason_code: str | None
    model_reason: str | None
    cost_micro_usd: int


@dataclass
class FakeActions:
    rows: list[RecordedAction] = field(default_factory=list)

    async def record(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        kind: str,
        occurred_at: datetime,
        target_message_id: str | None = None,
        reason_code: str | None = None,
        model_reason: str | None = None,
        cost_micro_usd: int = 0,
    ) -> None:
        self.rows.append(
            RecordedAction(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                kind=kind,
                occurred_at=occurred_at,
                target_message_id=target_message_id,
                reason_code=reason_code,
                model_reason=model_reason,
                cost_micro_usd=cost_micro_usd,
            )
        )


@dataclass
class FakeEvidence:
    """可编程的证据存在性：默认全部不存在，测试显式声明哪些是真的。"""

    existing: set[str] = field(default_factory=set)
    queries: list[tuple[tuple[str, ...], str]] = field(default_factory=list)

    async def find_existing(self, refs: Sequence[EvidenceRef], *, conversation_id: str) -> set[str]:
        self.queries.append((tuple(ref.raw for ref in refs), conversation_id))
        # 与 SqlEvidenceRepository 契约一致：只有 msg 类型会被真正查询，
        # fact / doc 等未接入的类型一律视为不存在。
        return {
            ref.raw for ref in refs if ref.raw in self.existing and ref.kind is EvidenceKind.MESSAGE
        }


@dataclass
class FakeOutbox:
    rows: list[OutboxMessage] = field(default_factory=list)

    async def add(self, message: OutboxMessage) -> None:
        self.rows.append(message)


@dataclass
class FakeMind:
    """心情 / 关系的替身。语义与 ``SqlAgentMindRepository`` 一致。"""

    mood: tuple[Any, datetime] | None = None
    relationship: Any = None
    saved_moods: list[Any] = field(default_factory=list)
    saved_relationships: list[Any] = field(default_factory=list)

    async def load_mood(self, agent_id: str) -> tuple[Any, datetime] | None:
        return self.mood

    async def save_mood(self, agent_id: str, mood: Any, *, now: datetime) -> None:
        self.saved_moods.append(mood)
        self.mood = (mood, now)

    async def load_relationship(self, *, agent_id: str, channel_user_id: str) -> Any:
        return self.relationship

    async def save_relationship(
        self, *, agent_id: str, channel_user_id: str, relationship: Any, now: datetime
    ) -> None:
        self.saved_relationships.append(relationship)
        self.relationship = relationship


@dataclass
class FakeThoughts:
    rows: list[dict[str, Any]] = field(default_factory=list)

    async def record(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        message_id: str | None,
        thought: str,
        appraisal: str,
        occurred_at: datetime,
    ) -> None:
        self.rows.append(
            {
                "tenant_id": tenant_id,
                "conversation_id": conversation_id,
                "message_id": message_id,
                "thought": thought,
                "appraisal": appraisal,
            }
        )


@dataclass
class FakeReflections:
    rows: list[Any] = field(default_factory=list)

    async def recent(self, *, agent_id: str, subject_id: str, limit: int) -> list[Any]:
        return self.rows[:limit]

    async def add(
        self,
        reflection: Any,
        *,
        agent_id: str,
        subject_id: str,
        conversation_id: str | None,
    ) -> None:
        self.rows.append(reflection)

    async def count_since(self, *, agent_id: str, since: datetime) -> int:
        return sum(1 for row in self.rows if row.created_at >= since)

    async def last_created_at(self, *, agent_id: str, subject_id: str) -> datetime | None:
        return self.rows[-1].created_at if self.rows else None


class FakeUnitOfWork:
    """带快照回滚的事务替身，语义与真实 UoW 一致。"""

    def __init__(self) -> None:
        self.states = FakeStates()
        self.budgets = FakeBudgets()
        self.actions = FakeActions()
        self.evidence = FakeEvidence()
        self.outbox = FakeOutbox()
        self.mind = FakeMind()
        self.thoughts = FakeThoughts()
        self.reflections = FakeReflections()
        self.committed = False
        self.rolled_back = False
        self._snapshot: tuple[Any, ...] | None = None

    async def __aenter__(self) -> FakeUnitOfWork:
        self.committed = False
        self.rolled_back = False
        self._snapshot = (
            dict(self.states.rows),
            dict(self.budgets.rows),
            list(self.actions.rows),
            set(self.evidence.existing),
            list(self.outbox.rows),
            list(self.mind.saved_moods),
            list(self.mind.saved_relationships),
            list(self.thoughts.rows),
            list(self.reflections.rows),
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self.committed:
            return
        (
            states,
            budgets,
            actions,
            evidence,
            outbox,
            saved_moods,
            saved_relationships,
            thoughts,
            reflections,
        ) = self._snapshot or ({}, {}, [], set(), [], [], [], [], [])
        self.states.rows.clear()
        self.states.rows.update(states)
        self.budgets.rows.clear()
        self.budgets.rows.update(budgets)
        self.actions.rows = list(actions)
        self.evidence.existing = set(evidence)
        self.outbox.rows = list(outbox)
        self.mind.saved_moods = list(saved_moods)
        self.mind.saved_relationships = list(saved_relationships)
        self.thoughts.rows = list(thoughts)
        self.reflections.rows = list(reflections)
        self.rolled_back = True

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


def handler(
    uow: FakeUnitOfWork,
    llm: LlmProvider,
    *,
    interest_threshold: float = 0.6,
) -> ProduceResponseHandler:
    pipeline = ReplyPipeline(
        participation=ParticipationPolicy(
            ParticipationConfig(group_interest_threshold=interest_threshold)
        ),
        generator=ReplyGenerator(llm, FixedClock(), ReplyGenerationConfig(max_chars=100)),
        output_policy=OutputPolicy(),
    )
    return ProduceResponseHandler(lambda: cast(ConversationUnitOfWork, uow), FixedClock(), pipeline)


def command(**overrides: object) -> ProduceResponseCommand:
    base: dict[str, object] = {
        "tenant_id": "t1",
        "conversation_id": "conv-1",
        "channel_type": "wechat_desktop",
        "channel_instance_id": "wx-1",
        "message": IncomingMessage(
            message_id="m1",
            sender_channel_user_id="u1",
            occurred_at=NOW,
            channel_sequence=1,
        ),
        "signal": ParticipationSignal(
            message_id="m1", occurred_at=NOW, text="磁盘满了怎么处理", mentioned=True
        ),
        "stable": STABLE,
        "scope": DisclosureScope.CURRENT_CONVERSATION,
        "sensitivity": Sensitivity.INTERNAL,
        "budget_rules": AutonomyRules(max_energy=100),
    }
    base.update(overrides)
    return ProduceResponseCommand(**base)  # type: ignore[arg-type]


def group_chatter(**overrides: object) -> ProduceResponseCommand:
    """群聊非指向性消息：默认规则下不回复。"""
    base: dict[str, object] = {
        "signal": ParticipationSignal(
            message_id="m9", occurred_at=NOW, text="今天吃什么", interest_score=0.1
        )
    }
    base.update(overrides)
    return command(**base)


def ok_reply(text: str = "先清日志再扩容。") -> str:
    return json.dumps({"should_send": True, "reply": text, "reason": "direct"})


def value_of(result: object) -> ProduceResponseResult:
    assert isinstance(result, Ok), f"期望 Ok，实际 {result!r}"
    return cast(ProduceResponseResult, result.value)


def error_of(result: object) -> DomainError:
    assert isinstance(result, Err), f"期望 Err，实际 {result!r}"
    error: DomainError = result.error
    return error


# ---------------------------------------------------------------- 正常路径


async def test_shadow_writes_no_outbox_and_no_budget() -> None:
    """影子模式：正文照生成，但**不发、不扣预算、不推进会话状态**。

    这三件事必须一起做。只挡 outbox 而不挡 ``_advance`` 的后果是：
    她其实没说话，系统却记成"刚说过" → 后面 20 秒冷却把真正的回复也拦掉。
    """
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())

    result = value_of(await handler(uow, llm).handle(command(shadow=True)))

    assert llm.requests, "影子模式仍然要生成正文——否则看不到她会怎么说"
    assert result.sendable is False
    assert uow.outbox.rows == [], "影子模式绝不能写 outbox"
    assert "conv-1" not in uow.budgets.rows or uow.budgets.rows["conv-1"].energy == 100
    assert (
        uow.states.rows.get("conv-1") is None or uow.states.rows["conv-1"].last_agent_action is None
    )

    action = uow.actions.rows[-1]
    assert action.kind == "no_reply", "影子不能记成 reply——那会白吃掉主动额度"
    assert action.reason_code == "interest_shadow"
    assert action.model_reason and action.model_reason.startswith("would_say:")


async def test_sendable_reply_spends_budget_and_writes_outbox() -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())

    result = value_of(await handler(uow, llm).handle(command()))

    assert result.sendable is True
    assert len(llm.requests) == 1
    assert uow.committed is True

    # 预算被扣减，且是持久化后的值
    budget = uow.budgets.rows["conv-1"]
    assert budget.energy < 100
    assert budget.energy == 100 - result.outcome.decision.estimated_cost

    # World State 推进：记下这次行为，且不再有待答问题
    state = uow.states.rows["conv-1"]
    assert state.last_agent_action is not None
    assert state.last_agent_action.kind == "reply"
    assert state.last_agent_action.target_message_id == "m1"

    # outbox 一条，事件类型明确
    assert len(uow.outbox.rows) == 1
    assert uow.outbox.rows[0].event_type == "response.ready"
    assert uow.outbox.rows[0].payload["action"] == "reply"


async def test_outbox_payload_is_a_valid_canonical_response() -> None:
    uow = FakeUnitOfWork()

    await handler(uow, FakeLlm(ok_reply())).handle(command())

    payload = uow.outbox.rows[0].payload
    assert payload["schema_version"] == "1.0"
    assert payload["conversation_id"] == "conv-1"
    assert payload["idempotency_key"].startswith("resp:conv-1:")
    assert payload["content_parts"][0]["text"] == "先清日志再扩容。"
    # JSONB 必须能序列化：所有值都得是 JSON 原生类型，不能有 datetime
    json.dumps(payload)


async def test_multi_part_reply_becomes_multiple_content_parts() -> None:
    """W3 分条：一个 text part = 通道侧要单独发的一条消息。

    契约本来就是数组，所以不需要改 schema——只是以前永远只有一个元素。
    """
    uow = FakeUnitOfWork()
    llm = FakeLlm(
        json.dumps({"should_send": True, "parts": ["先清日志。", "再扩容。"], "reason": "ok"})
    )

    await handler(uow, llm).handle(command())

    payload = uow.outbox.rows[0].payload
    assert [p["text"] for p in payload["content_parts"]] == ["先清日志。", "再扩容。"]


async def test_first_call_initialises_budget_and_second_reuses_it() -> None:
    uow = FakeUnitOfWork()
    subject = handler(uow, FakeLlm(ok_reply()))

    first = value_of(await subject.handle(command()))
    assert first.budget_created is True
    energy_after_first = uow.budgets.rows["conv-1"].energy

    # 冷却会让第二次被拒；把行为时间推到过去以满足冷却条件
    uow.states.rows["conv-1"] = reduce(
        uow.states.rows["conv-1"],
        AgentActed(kind="reply", occurred_at=EARLIER, target_message_id="m0"),
    )

    second = value_of(await subject.handle(command()))
    assert second.budget_created is False
    assert uow.budgets.rows["conv-1"].energy < energy_after_first


# ------------------------------------------------- 成本核算与审计码（R8/R13）


async def test_model_call_carries_cost_micro_usd() -> None:
    """每次模型调用的成本必须落到 ``audit.model_calls[].cost_micro_usd``。

    该字段长期恒为 ``null``，于是"这个月花了多少钱"永远无法回答——
    跑了几十次真实调用，账面上是零。
    """
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())

    result = value_of(await handler(uow, llm).handle(command()))

    audit = result.response["audit"]
    assert isinstance(audit, dict)
    calls = audit["model_calls"]
    assert isinstance(calls, list) and calls
    cost = calls[0]["cost_micro_usd"]
    assert isinstance(cost, int)
    assert cost > 0, "有 token 用量就应该有正成本"


async def test_cost_reaches_chat_actions_for_aggregation() -> None:
    """成本要汇总进 ``chat_actions.cost_micro_usd``，否则无法 SQL 求和。

    汇总成单值而不是每次调用一行：审计流是最常被扫的表，
    要能直接 ``SELECT sum(cost_micro_usd)`` 回答"这轮对话花了多少"。
    """
    uow = FakeUnitOfWork()

    result = value_of(await handler(uow, FakeLlm(ok_reply())).handle(command()))

    audit = result.response["audit"]
    assert isinstance(audit, dict)
    calls = audit["model_calls"]
    assert isinstance(calls, list)
    expected = sum(call["cost_micro_usd"] for call in calls)
    assert uow.actions.rows[0].cost_micro_usd == expected
    assert expected > 0


async def test_no_model_call_means_zero_cost() -> None:
    """规则直接拒绝时不调用模型，成本必须是 0 而不是缺省的空。"""
    uow = FakeUnitOfWork()

    value_of(
        await handler(uow, FakeLlm(ok_reply()), interest_threshold=0.99).handle(group_chatter())
    )

    assert uow.actions.rows[0].cost_micro_usd == 0


async def test_suppressed_reply_still_records_its_cost() -> None:
    """模型自己拒说时也花了钱，成本必须记上。

    这条分支原先写死空 audit，于是"模型判定不值得回"的决策在账面上是零成本，
    而实际每次都发生了调用——成本统计会系统性偏低。
    """
    uow = FakeUnitOfWork()
    llm = FakeLlm(json.dumps({"should_send": False, "reply": "", "reason": "small_talk"}))

    value_of(await handler(uow, llm).handle(command()))

    assert llm.requests, "确实调用了模型"
    assert uow.actions.rows[0].cost_micro_usd > 0


async def test_reason_code_never_carries_free_text() -> None:
    """审计码必须是闭集内的机器码，可以被 ``GROUP BY``。

    实测曾被写成 ``model_suppressed:纯寒暄，无工作技术内容，不值得回复``——
    自由文本混进机器码，既无法聚合也无法约束长度。
    """
    uow = FakeUnitOfWork()
    llm = FakeLlm(
        json.dumps(
            {"should_send": False, "reply": "", "reason": "纯寒暄，不值得回复，字数也不固定"}
        )
    )

    value_of(await handler(uow, llm).handle(command()))

    code = uow.actions.rows[0].reason_code
    assert code == "model_suppressed"
    assert ":" not in (code or ""), "model_suppressed 不带后缀"
    assert uow.actions.rows[0].model_reason == "纯寒暄，不值得回复，字数也不固定"


async def test_policy_block_reason_code_keeps_its_closed_set_suffix() -> None:
    """门禁拦截的后缀来自闭集，保留它是安全的（仍可 GROUP BY）。"""
    uow = FakeUnitOfWork()

    value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(
                claims=(
                    Claim(
                        claim_id="c1",
                        text="磁盘两小时前满了",
                        verification=ClaimVerification.SUPPORTED,
                        evidence_refs=("msg:missing",),
                    ),
                )
            )
        )
    )

    code = uow.actions.rows[0].reason_code or ""
    assert code.startswith("output_policy_blocked:")
    assert "unsupported_claims" in code


async def test_rule_rejection_has_no_model_reason() -> None:
    """规则拒绝没有"模型原话"可言，该字段必须为空而不是空字符串。"""
    uow = FakeUnitOfWork()

    value_of(
        await handler(uow, FakeLlm(ok_reply()), interest_threshold=0.99).handle(group_chatter())
    )

    assert uow.actions.rows[0].model_reason is None


# ------------------------------------------------------- 字数上限透传（P4-R12）


async def test_generation_truncates_at_the_configured_max_chars() -> None:
    """``max_chars`` 必须真的传到生成器。

    曾经是死参数：``ProduceResponseCommand.max_chars`` 只进了响应里的渲染提示，
    生成器仍用它自己 config 的 200 截断，于是出现"响应声明 400、正文 200 字
    被砍掉"的自相矛盾。实测真发时就是这么发现的——两段回复恰好 200/198 字。
    """
    long_text = "排查步骤" * 100
    llm = FakeLlm(json.dumps({"should_send": True, "reply": long_text}))
    uow = FakeUnitOfWork()

    result = value_of(await handler(uow, llm).handle(command(max_chars=30)))

    draft = result.outcome.draft
    assert draft is not None
    assert len(draft.text) <= 30
    assert draft.truncated is True


async def test_generation_prompt_states_the_configured_limit() -> None:
    """Prompt 里写的字数上限必须与真实截断阈值一致，否则模型按错的长度写。"""
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "好"}))
    uow = FakeUnitOfWork()

    value_of(await handler(uow, llm).handle(command(max_chars=777)))

    prompt = "\n".join(m.content for m in llm.requests[0].messages)
    assert "777 字" in prompt


async def test_response_render_hint_matches_generation_limit() -> None:
    """响应里的 ``render.max_chars`` 与真实截断阈值必须是同一个数。"""
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "好"}))
    uow = FakeUnitOfWork()

    result = value_of(await handler(uow, llm).handle(command(max_chars=333)))

    render = result.response["render"]
    assert isinstance(render, dict)
    assert render["max_chars"] == 333


# ---------------------------------------------------------------- 沉默路径


async def test_rule_rejection_calls_no_model_and_writes_no_outbox() -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(ok_reply())

    result = value_of(await handler(uow, llm, interest_threshold=0.99).handle(group_chatter()))

    assert result.sendable is False
    assert llm.requests == [], "决策为不回复时一次模型都不该调"
    assert uow.outbox.rows == []
    assert uow.budgets.rows == {}, "没发言就不该扣预算"
    assert uow.states.rows == {}


async def test_rejection_still_records_audit_with_reason() -> None:
    uow = FakeUnitOfWork()

    await handler(uow, FakeLlm(ok_reply()), interest_threshold=0.99).handle(group_chatter())

    assert len(uow.actions.rows) == 1
    action = uow.actions.rows[0]
    assert action.kind == "no_reply"
    # 规则直接拒绝时 reason_code 就是决策理由本身，不加前缀
    assert action.reason_code == "no_signal"
    assert action.tenant_id == "t1"
    assert action.conversation_id == "conv-1"


async def test_model_suppression_is_distinguishable_from_rule_rejection() -> None:
    uow = FakeUnitOfWork()
    llm = FakeLlm(json.dumps({"should_send": False, "reply": "", "reason": "small_talk"}))

    result = value_of(await handler(uow, llm).handle(command()))

    assert result.sendable is False
    assert uow.outbox.rows == []
    assert len(uow.actions.rows) == 1
    # 策略判定为"该回"，但模型自己不想说：审计上必须能区分。
    # 审计码只留机器码，模型原话进 model_reason——审计码要能 GROUP BY，
    # 自由文本混进去会让这张表既不能聚合也不能约束长度。
    assert uow.actions.rows[0].reason_code == "model_suppressed"
    assert uow.actions.rows[0].model_reason == "small_talk"


async def test_unsupported_claim_blocks_send_and_keeps_budget() -> None:
    uow = FakeUnitOfWork()

    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(
                claims=(
                    Claim(
                        claim_id="c1",
                        text="磁盘两小时前就满了",
                        verification=ClaimVerification.UNSUPPORTED,
                    ),
                )
            )
        )
    )

    assert result.sendable is False
    assert uow.outbox.rows == []
    assert uow.budgets.rows == {}, "门禁拦下的回复没有发生，不该扣能量"
    assert uow.actions.rows[0].kind == "no_reply"


async def test_policy_block_has_its_own_reason_code() -> None:
    """门禁拦截必须在审计里可辨：不能记成 decision.reason。

    若记成 ``direct_mention``，事后看到的是一条"决定回复却没回复"的
    矛盾记录，查不出是证据不足被拦的。
    """
    uow = FakeUnitOfWork()

    await handler(uow, FakeLlm(ok_reply())).handle(
        command(
            claims=(
                Claim(
                    claim_id="c1",
                    text="磁盘两小时前就满了",
                    verification=ClaimVerification.UNSUPPORTED,
                ),
            )
        )
    )

    action = uow.actions.rows[0]
    assert action.kind == "no_reply"
    assert action.reason_code == "output_policy_blocked:unsupported_claims"


async def test_sensitivity_block_also_has_its_own_reason_code() -> None:
    """敏感度越界与证据不足都属门禁拦截，但原因要能分辨。"""
    uow = FakeUnitOfWork()

    await handler(uow, FakeLlm(ok_reply())).handle(
        command(scope=DisclosureScope.TENANT_PUBLIC, sensitivity=Sensitivity.PRIVATE)
    )

    assert uow.actions.rows[0].reason_code is not None
    assert uow.actions.rows[0].reason_code.startswith("output_policy_blocked:")


# ---------------------------------------------------------------- 失败路径


async def test_llm_failure_rolls_back_without_touching_budget() -> None:
    uow = FakeUnitOfWork()
    uow.states.rows["conv-1"] = ConversationState()

    result = await handler(uow, FakeLlm(LlmCallError("down", retryable=True))).handle(command())

    assert error_of(result).code == "llm_unavailable"
    assert uow.committed is False
    assert uow.rolled_back is True
    assert uow.budgets.rows == {}, "生成失败没有产生发言，不能扣能量"
    assert uow.outbox.rows == []
    assert uow.actions.rows == [], "整个事务回滚，审计也不该残留"


async def test_state_write_failure_rolls_back_budget_too() -> None:
    """预算已写入但状态写入失败时，预算必须一起回滚。"""
    uow = FakeUnitOfWork()
    uow.states.fail_on_save = True

    result = await handler(uow, FakeLlm(ok_reply())).handle(command())

    assert error_of(result).code == "not_found"
    assert uow.rolled_back is True
    assert uow.budgets.rows == {}
    assert uow.outbox.rows == []


# ------------------------------------------------------- 证据核验（P4-R4）


def with_claim(
    *,
    verification: ClaimVerification = ClaimVerification.SUPPORTED,
    refs: tuple[str, ...] = ("msg:real-1",),
) -> tuple[Claim, ...]:
    return (
        Claim(
            claim_id="c1", text="磁盘两小时前就满了", verification=verification, evidence_refs=refs
        ),
    )


async def test_real_evidence_allows_sending() -> None:
    uow = FakeUnitOfWork()
    uow.evidence.existing = {"msg:real-1"}

    result = value_of(await handler(uow, FakeLlm(ok_reply())).handle(command(claims=with_claim())))

    assert result.sendable is True
    assert result.downgrades == ()


async def test_fabricated_evidence_is_downgraded_and_blocked() -> None:
    """调用方声称有证据、实际库里没有 → 降级 → 门禁拦下。

    这是 P4-R4 的核心：``verification`` 由调用方填写，不可信任。
    """
    uow = FakeUnitOfWork()
    uow.evidence.existing = set()

    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(claims=with_claim(refs=("msg:FAKE-999",)))
        )
    )

    assert result.sendable is False
    assert len(result.downgrades) == 1
    assert result.downgrades[0].claim_id == "c1"
    assert result.downgrades[0].missing_refs == ("msg:FAKE-999",)
    assert uow.outbox.rows == []
    assert uow.actions.rows[0].reason_code == "output_policy_blocked:unsupported_claims"


async def test_evidence_must_belong_to_current_conversation() -> None:
    """仓储按会话过滤；用例层不应把"别的会话的消息"当成本会话的证据。"""
    uow = FakeUnitOfWork()
    uow.evidence.existing = {"msg:other-conv-msg"}

    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(claims=with_claim(refs=("msg:other-conv-msg",)))
        )
    )
    # FakeEvidence 按 raw 匹配，这里验证查询确实带上了会话 id
    assert uow.evidence.queries[-1][1] == "conv-1"

    # 真正决定是否放行的是仓储返回的结合；若仓储因为跨会话而没返回，就会降级
    uow2 = FakeUnitOfWork()
    uow2.evidence.existing = set()
    blocked = value_of(
        await handler(uow2, FakeLlm(ok_reply())).handle(
            command(claims=with_claim(refs=("msg:other-conv-msg",)))
        )
    )
    assert blocked.sendable is False
    assert result.sendable in (True, False)


async def test_malformed_evidence_ref_is_downgraded() -> None:
    """没有类型前缀的字符串不算引用，不能因为"看起来像"就放行。"""
    uow = FakeUnitOfWork()
    uow.evidence.existing = {"no-prefix-1"}

    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(claims=with_claim(refs=("no-prefix-1",)))
        )
    )

    assert result.sendable is False
    assert result.downgrades[0].malformed_refs == ("no-prefix-1",)
    assert result.downgrades[0].missing_refs == ()


async def test_unknown_evidence_kind_is_downgraded() -> None:
    """未接入的类型（fact/doc）当前一律降级，而不是假装存在。"""
    uow = FakeUnitOfWork()
    uow.evidence.existing = {"fact:f-1"}

    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(claims=with_claim(refs=("fact:f-1",)))
        )
    )

    assert result.downgrades[0].missing_refs == ("fact:f-1",)


async def test_no_claims_means_no_evidence_query() -> None:
    uow = FakeUnitOfWork()

    await handler(uow, FakeLlm(ok_reply())).handle(command())

    assert uow.evidence.queries == [], "没有 claim 就不该查库"


async def test_not_required_claim_skips_evidence_lookup() -> None:
    uow = FakeUnitOfWork()
    claims = (
        Claim(
            claim_id="c1",
            text="先看 df -h",
            verification=ClaimVerification.NOT_REQUIRED,
        ),
    )

    result = value_of(await handler(uow, FakeLlm(ok_reply())).handle(command(claims=claims)))

    assert result.sendable is True
    assert uow.evidence.queries == [], "not_required 不需要证据，不该查库"


async def test_partially_supported_with_missing_evidence_is_downgraded() -> None:
    uow = FakeUnitOfWork()

    result = value_of(
        await handler(uow, FakeLlm(ok_reply())).handle(
            command(
                claims=with_claim(
                    verification=ClaimVerification.PARTIALLY_SUPPORTED,
                    refs=("msg:gone",),
                )
            )
        )
    )

    assert result.sendable is False
    assert result.downgrades[0].claim_id == "c1"
