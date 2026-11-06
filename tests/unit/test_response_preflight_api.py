from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import cast

from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus.modules.conversation.application.produce_response import ProduceResponseHandler
from nexus.modules.conversation.application.receive_event import ReceiveEventHandler
from nexus.modules.conversation.interface.http import InternalApi, build_router
from nexus.shared.application.clock import Clock

Preflight = Callable[[str, str, str, str, Sequence[str]], Awaitable[bool]]


async def _ensure_conversation(
    conversation_id: str,
    tenant_id: str,
    workspace_id: str | None,
    channel_type: str,
    channel_instance_id: str,
) -> None:
    raise AssertionError("Preflight must not ensure or mutate a conversation")


def _client(preflight: Preflight | None) -> TestClient:
    api = InternalApi(
        receive_event=cast(ReceiveEventHandler, object()),
        produce_response=cast(ProduceResponseHandler, object()),
        ensure_conversation=_ensure_conversation,
        clock=cast(Clock, object()),
        response_source_is_valid=preflight,
    )
    app = FastAPI()
    app.include_router(build_router(api), prefix="/internal")
    return TestClient(app)


def test_response_preflight_returns_source_validity_without_mutation() -> None:
    calls: list[tuple[str, str, str, str, tuple[str, ...]]] = []

    async def preflight(
        tenant_id: str,
        conversation_id: str,
        instance_id: str,
        source_id: str,
        source_refs: Sequence[str],
    ) -> bool:
        calls.append((tenant_id, conversation_id, instance_id, source_id, tuple(source_refs)))
        return False

    with _client(preflight) as client:
        response = client.post(
            "/internal/responses/preflight",
            json={
                "tenant_id": "tenant-a",
                "conversation_id": "conversation-a",
                "channel_instance_id": "instance-a",
                "source_message_id": "source-a",
                "response_id": "response-123",
            },
        )

    assert response.status_code == 200
    assert response.json() == {"sendable": False}
    assert calls == [("tenant-a", "conversation-a", "instance-a", "source-a", ())]


def test_response_preflight_fails_closed_when_not_wired() -> None:
    with _client(None) as client:
        response = client.post(
            "/internal/responses/preflight",
            json={
                "tenant_id": "tenant-a",
                "conversation_id": "conversation-a",
                "channel_instance_id": "instance-a",
                "source_message_id": "source-a",
                "response_id": "response-123",
            },
        )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "response_preflight_unavailable"
