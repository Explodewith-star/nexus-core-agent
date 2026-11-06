"""会话内遗忘门的单元测试。

这个门的价值全在**不该删的时候不删**，所以测试重点不是"能删"，而是：

* 「我忘了带钥匙」不能被当成遗忘请求（规则预筛就该拦掉，一次模型都不调）；
* 问了确认之后，不是"确认"的回复**不执行**——包括用户先问了别的事；
* 过了有效期回"确认"不执行；
* 确认语里不能出现被删的内容本身，且必须说明"其它回复都算取消"；
* 门自己不能抛异常（它坏了最多是这句话没被当成遗忘请求）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nexus.modules.knowledge.application.forget import ForgetOutcome
from nexus.modules.knowledge.application.forget_intent import ForgetIntentGate
from nexus.modules.knowledge.application.ports import PendingForget
from nexus.modules.knowledge.domain.forget import ForgetRequest
from nexus.shared.application.llm import (
    LlmCallError,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    LlmUsage,
)

NOW = datetime(2026, 10, 31, 23, 0, tzinfo=UTC)
TENANT = "t1"
IDENTITY = "idn_test"
WXID = "wxid_friend"


class StubLlm(LlmProvider):
    def __init__(self, payload: str | Exception) -> None:
        self._payload = payload
        self.calls = 0

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.calls += 1
        if isinstance(self._payload, Exception):
            raise self._payload
        return LlmResponse(text=self._payload, model=request.model, usage=LlmUsage(), latency_ms=1)


class StubIdentity:
    async def resolve(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        display_name: str | None = None,
    ) -> str:
        return IDENTITY


@dataclass
class FakeRequests:
    pending: PendingForget | None = None
    opened: list[tuple[tuple[str, ...], str]] = field(default_factory=list)
    opened_at: list[datetime | None] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    stored: dict[int, ForgetRequest] = field(default_factory=dict)
    transition_ok: bool = True
    _next_id: int = 1

    async def open(
        self,
        *,
        tenant_id: str,
        request: ForgetRequest,
        requested_by: str,
        status: str = "pending",
        requested_at: datetime | None = None,
    ) -> int:
        self.opened.append((request.predicates, status))
        self.opened_at.append(requested_at)
        request_id = self._next_id
        self._next_id += 1
        self.stored[request_id] = request
        return request_id

    async def begin(self, *, request_id: int, tenant_id: str) -> None:
        return None

    async def find_pending(
        self, *, tenant_id: str, subject_identity_id: str
    ) -> PendingForget | None:
        return self.pending

    async def transition_confirmation(
        self, *, request_id: int, tenant_id: str, status: str, at: datetime
    ) -> bool:
        if self.transition_ok:
            self.closed.append(status)
        return self.transition_ok

    async def mark_targets(
        self, *, request_id: int, tenant_id: str, completed: Sequence[str]
    ) -> None:
        return None

    async def close(self, *, request_id: int, tenant_id: str, status: str, at: datetime) -> None:
        self.closed.append(status)


@dataclass
class FakeExecutor:
    outcome: ForgetOutcome | None = None
    resumed: list[int] = field(default_factory=list)

    async def resume(self, *, request_id: int, tenant_id: str) -> ForgetOutcome | None:
        self.resumed.append(request_id)
        return self.outcome


def gate(
    *,
    llm: LlmProvider | None = None,
    requests: FakeRequests | None = None,
    executor: FakeExecutor | None = None,
    ttl_seconds: int = 900,
    enabled: bool = True,
) -> tuple[ForgetIntentGate, StubLlm, FakeRequests, FakeExecutor]:
    llm = llm or StubLlm('{"forget": false, "predicates": [], "scope": "some"}')
    requests = requests or FakeRequests()
    executor = executor or FakeExecutor()
    return (
        ForgetIntentGate(
            llm=llm,
            identity=StubIdentity(),
            requests=requests,
            executor=executor,
            model="stub",
            confirmation_ttl_seconds=ttl_seconds,
            enabled=enabled,
        ),
        llm,  # type: ignore[return-value]
        requests,
        executor,
    )


async def ask(target: ForgetIntentGate, text: str, *, at: datetime = NOW) -> Any:
    return await target.intercept(
        tenant_id=TENANT,
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        channel_user_id=WXID,
        text=text,
        at=at,
    )


# ------------------------------------------------------------ 不该触发


@pytest.mark.parametrize(
    "text",
    [
        "你忘了吧",
        "最近记性不好老忘事",
        "忘掉这个功能挺难的",
    ],
)
async def test_sentences_without_self_reference_never_reach_the_model(text: str) -> None:
    """没有"我"的"忘"几乎一定不是遗忘请求，连一次调用都不该花。"""
    target, llm, requests, _ = gate()

    assert await ask(target, text) is None
    assert llm.calls == 0
    assert requests.opened == []


@pytest.mark.parametrize("text", ["我忘了带钥匙", "钥匙我忘在公司了"])
async def test_ordinary_forgetting_is_rejected_by_the_model(text: str) -> None:
    """「我忘了X」形式上与遗忘请求无法用规则区分（都有"忘"和"我"），
    所以必须问一次模型。但它不该产生任何请求，更不该删东西。
    """
    target, llm, requests, _ = gate(
        llm=StubLlm('{"forget": false, "predicates": [], "scope": "some"}')
    )

    assert await ask(target, text) is None
    assert llm.calls == 1
    assert requests.opened == []


async def test_model_says_not_a_forget_request() -> None:
    target, llm, requests, _ = gate(llm=StubLlm('{"forget": false, "predicates": []}'))

    assert await ask(target, "忘掉我上次说的那些吧") is None
    assert llm.calls == 1
    assert requests.opened == []


async def test_disabled_gate_does_nothing() -> None:
    target, llm, _, _ = gate(enabled=False)

    assert await ask(target, "忘掉我的城市") is None
    assert llm.calls == 0


async def test_llm_failure_is_not_fatal() -> None:
    """识别失败只该让这句话走正常回复，不该抛错把消息卡住。"""
    target, _, _, _ = gate(llm=StubLlm(LlmCallError("boom", retryable=True)))

    assert await ask(target, "忘掉我的城市") is None


# ------------------------------------------------------------ 询问确认


async def test_detected_intent_asks_instead_of_deleting() -> None:
    """识别到意图后**只问不做**。这是删除不可逆的兜底。"""
    target, _, requests, executor = gate(
        llm=StubLlm('{"forget": true, "predicates": ["city"], "scope": "some"}')
    )

    intercept = await ask(target, "忘掉我住在哪个城市")

    assert intercept is not None
    assert intercept.action == "confirmation_requested"
    assert "所在城市" in intercept.reply
    assert "确认" in intercept.reply
    assert executor.resumed == [], "问的时候不能删"
    assert requests.opened == [(("city",), "awaiting_confirmation")]
    # TTL 用消息时钟：必须把本次消息时间一起存下来，否则两次时间不同源、
    # "确认"会被永远判成过期（实测踩到）。
    assert requests.opened_at == [NOW]


async def test_confirmation_text_says_other_replies_cancel() -> None:
    """必须明确"其它回复都算取消"，否则用户回"稍等"时不知道会发生什么。"""
    target, _, _, _ = gate(llm=StubLlm('{"forget": true, "predicates": ["city"], "scope": "some"}'))

    intercept = await ask(target, "忘掉我的城市")

    assert intercept is not None
    assert "取消" in intercept.reply


async def test_scope_all_is_spelled_out_in_the_question() -> None:
    """「全部记忆」是最危险的一档，确认语必须把它说明白。"""
    target, _, requests, _ = gate(llm=StubLlm('{"forget": true, "predicates": [], "scope": "all"}'))

    intercept = await ask(target, "把我所有的记忆都删掉")

    assert intercept is not None
    assert "全部" in intercept.reply
    assert requests.opened == [((), "awaiting_confirmation")]


async def test_unknown_predicates_from_model_are_dropped() -> None:
    """模型编出来的谓词不能进请求——词表是封闭的。"""
    target, _, requests, _ = gate(
        llm=StubLlm('{"forget": true, "predicates": ["tech_stack", "city"], "scope": "some"}')
    )

    await ask(target, "忘掉我的技术栈和城市")

    assert requests.opened == [(("city",), "awaiting_confirmation")]


# ------------------------------------------------------------ 处理确认


def pending_request(
    *, at: datetime = NOW, predicates: tuple[str, ...] = ("city",)
) -> PendingForget:
    return PendingForget(
        request_id=7,
        requested_at=at,
        request=ForgetRequest(subject_identity_id=IDENTITY, predicates=predicates),
    )


async def test_confirm_executes_the_same_request_row() -> None:
    """用同一行执行，不另起一条——否则审计里会是两条看不出关联的记录。"""
    requests = FakeRequests(pending=pending_request())
    executor = FakeExecutor(
        outcome=ForgetOutcome(request_id=7, status="completed", deleted_facts=1, deleted_vectors=2)
    )
    target, llm, _, _ = gate(requests=requests, executor=executor)

    intercept = await ask(target, "确认")

    assert intercept is not None
    assert intercept.action == "forget_executed"
    assert executor.resumed == [7]
    assert llm.calls == 0, "确认是闭集短词，不该再问模型"
    assert "已" in intercept.reply


async def test_cancel_does_not_execute() -> None:
    requests = FakeRequests(pending=pending_request())
    executor = FakeExecutor()
    target, _, _, _ = gate(requests=requests, executor=executor)

    intercept = await ask(target, "取消")

    assert intercept is not None
    assert intercept.action == "forget_cancelled"
    assert executor.resumed == []
    assert requests.closed == ["cancelled"]


async def test_unrelated_reply_neither_executes_nor_cancels() -> None:
    """用户可能先问别的，下一句才说"确认"。保留请求比擅自取消更符合预期。"""
    requests = FakeRequests(pending=pending_request())
    executor = FakeExecutor()
    target, _, _, _ = gate(requests=requests, executor=executor)

    intercept = await ask(target, "等等，我先问个事")

    assert intercept is None
    assert executor.resumed == []
    assert requests.closed == []


async def test_confirmation_long_sentence_is_not_treated_as_consent() -> None:
    """「确认一下明天开会时间」不是同意删除。只认整句就是确认短词。"""
    requests = FakeRequests(pending=pending_request())
    executor = FakeExecutor()
    target, _, _, _ = gate(requests=requests, executor=executor)

    intercept = await ask(target, "确认一下明天开会时间")

    assert intercept is None
    assert executor.resumed == []


async def test_expired_confirmation_does_not_execute() -> None:
    """三天后随口一句"确认"不能把数据删掉。"""
    requests = FakeRequests(pending=pending_request(at=NOW - timedelta(hours=2)))
    executor = FakeExecutor(outcome=ForgetOutcome(request_id=7, status="completed"))
    target, _, _, _ = gate(requests=requests, executor=executor, ttl_seconds=900)

    intercept = await ask(target, "确认")

    assert intercept is not None
    assert intercept.action == "confirmation_expired"
    assert executor.resumed == []


async def test_failed_execution_is_reported_as_failure_not_success() -> None:
    """清理失败不能回"已经删掉了"——那是最糟糕的谎。"""
    requests = FakeRequests(pending=pending_request())
    executor = FakeExecutor(
        outcome=ForgetOutcome(request_id=7, status="partial", failed_targets=("vector_index",))
    )
    target, _, _, _ = gate(requests=requests, executor=executor)

    intercept = await ask(target, "确认")

    assert intercept is not None
    assert "没" in intercept.reply or "失败" in intercept.reply
    assert "已经删掉" not in intercept.reply
    assert "人工检查" in intercept.reply
    assert "稍后我再试" not in intercept.reply


async def test_unavailable_execution_does_not_promise_automatic_retry() -> None:
    requests = FakeRequests(pending=pending_request())
    target, _, _, _ = gate(requests=requests, executor=FakeExecutor(outcome=None))

    intercept = await ask(target, "确认")

    assert intercept is not None
    assert "无法确认" in intercept.reply
    assert "人工检查" in intercept.reply


async def test_competing_confirmation_does_not_restart_the_execution() -> None:
    requests = FakeRequests(pending=pending_request(), transition_ok=False)
    executor = FakeExecutor()
    target, _, _, _ = gate(requests=requests, executor=executor)

    intercept = await ask(target, "确认")

    assert intercept is not None
    assert "无法确认" in intercept.reply
    assert executor.resumed == []
