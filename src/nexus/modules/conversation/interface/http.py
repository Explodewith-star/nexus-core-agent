"""入站事件的 HTTP 接口。

只做三件事：解析与校验契约、调用用例、把 ``Result`` 映射为响应。
不含任何业务判断。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from nexus.contracts.canonical_event import CanonicalEvent
from nexus.modules.conversation.application.receive_event import ReceiveEventHandler
from nexus.modules.conversation.interface.mapping import to_command
from nexus.shared.application.result import Err


def build_router(handler: ReceiveEventHandler) -> APIRouter:
    router = APIRouter(tags=["ingest"])

    @router.post("/events")
    async def receive_event(event: CanonicalEvent) -> dict[str, Any]:
        result = await handler.handle(to_command(event))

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

    return router
