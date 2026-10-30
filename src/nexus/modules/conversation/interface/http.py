"""内部 HTTP 接口。

只做三件事：解析与校验契约、调用用例、把 ``Result`` 映射为响应。
不含任何业务判断——包括"会话不存在时先建一个"，那是组合根提供的前置动作。

``/events`` 与 ``/replies`` 的职责边界：

* ``/events``：把渠道事件**入库**（P1 垂直切片）。只负责"收到并记下"。
* ``/replies``：对一条消息**生成回复**（P4-R1 接线）。负责"要不要回、回什么"。

两件事分开，是因为生产环境里它们由不同触发者驱动：事件由通道推送，
回复由 outbox 消费者或定时任务驱动。合并成一个接口会让"重放事件"
和"重新生成回复"混在一起。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, HTTPException

from nexus.contracts.canonical_event import CanonicalEvent
from nexus.modules.conversation.application.produce_response import (
    ProduceResponseHandler,
    ProduceResponseResult,
    reason_code,
)
from nexus.modules.conversation.application.receive_event import ReceiveEventHandler
from nexus.modules.conversation.interface.mapping import to_command, to_reply_command
from nexus.modules.conversation.interface.schemas import (
    DecisionView,
    ReplyRequestBody,
    ReplyResponseBody,
)
from nexus.shared.application.clock import Clock
from nexus.shared.application.result import Err

#: 幂等前置动作：确保会话行存在（接口层不做持久化，由组合根注入实现）。
EnsureConversation = Callable[[str, str, str | None, str, str], Awaitable[None]]


@dataclass(frozen=True)
class InternalApi:
    receive_event: ReceiveEventHandler
    produce_response: ProduceResponseHandler
    ensure_conversation: EnsureConversation
    clock: Clock


def build_router(api: InternalApi) -> APIRouter:
    router = APIRouter(tags=["internal"])

    @router.post("/events")
    async def receive_event(event: CanonicalEvent) -> dict[str, Any]:
        result = await api.receive_event.handle(to_command(event))

        if isinstance(result, Err):
            error = result.error
            raise HTTPException(
                status_code=error.http_status,
                detail={"code": error.code, "message": str(error)},
            )

        body = result.value
        return {
            "conversation_id": body.conversation_id,
            "duplicate": body.duplicate,
            "outcome": None if body.outcome is None else body.outcome.value,
        }

    @router.post("/replies", response_model=ReplyResponseBody)
    async def produce_reply(payload: ReplyRequestBody) -> ReplyResponseBody:
        await api.ensure_conversation(
            payload.conversation_id,
            payload.tenant_id,
            payload.workspace_id,
            payload.channel_type,
            payload.channel_instance_id,
        )

        result = await api.produce_response.handle(to_reply_command(payload, now=api.clock.now()))

        if isinstance(result, Err):
            error = result.error
            raise HTTPException(
                status_code=error.http_status,
                detail={"code": error.code, "message": str(error)},
            )

        return _view(result.value)

    return router


def _view(body: ProduceResponseResult) -> ReplyResponseBody:
    outcome = body.outcome
    draft = outcome.draft
    policy = outcome.policy
    return ReplyResponseBody(
        sendable=body.sendable,
        action=str(body.response["action"]),
        decision=DecisionView(
            should_reply=outcome.decision.should_reply,
            reason=outcome.decision.reason.value,
            estimated_cost=outcome.decision.estimated_cost,
            confidence=outcome.decision.confidence,
        ),
        reply_text=None if draft is None else draft.text,
        model_calls=1 if draft is not None else 0,
        blocked_reasons=([] if policy is None or policy.allowed else list(policy.reasons)),
        evidence_downgrades=[f"{item.claim_id}: {item.reason}" for item in body.downgrades],
        audit_reason_code=reason_code(outcome),
        budget_initialised=body.budget_created,
        response=body.response,
    )
