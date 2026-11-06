from __future__ import annotations

import json

import httpx
import pytest

from nexus_channel_wechat.response_preflight import (
    HttpResponseSourcePreflight,
    SourcePreflightRejectedError,
    SourcePreflightUnavailableError,
)


def payload() -> dict[str, object]:
    return {
        "response_id": "response-123",
        "scope": {"tenant_id": "tenant-a"},
        "conversation_id": "conversation-a",
        "channel": {"channel_instance_id": "instance-a"},
        "reply_to": {"message_id": "source-a"},
        "ext": {"memory_source_refs": ["msg:source-a", "fact:fact-a"]},
    }


def test_preflight_sends_only_source_coordinates_and_bearer_auth() -> None:
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"sendable": True})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    preflight = HttpResponseSourcePreflight("http://platform.test", token="t" * 32, client=client)

    assert preflight(payload())
    assert len(seen) == 1
    request = seen[0]
    assert request.url.path == "/internal/responses/preflight"
    assert request.headers["authorization"] == f"Bearer {'t' * 32}"
    assert json.loads(request.read()) == {
        "tenant_id": "tenant-a",
        "conversation_id": "conversation-a",
        "channel_instance_id": "instance-a",
        "source_message_id": "source-a",
        "response_id": "response-123",
        "source_refs": ["msg:source-a", "fact:fact-a"],
    }


def test_preflight_rejects_corrected_source() -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"sendable": False})
        )
    )
    preflight = HttpResponseSourcePreflight("http://platform.test", token="t" * 32, client=client)

    assert not preflight(payload())


@pytest.mark.parametrize("status_code", [408, 425, 429, 500, 503])
def test_temporary_platform_failure_is_retryable(status_code: int) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(status_code))
    )
    preflight = HttpResponseSourcePreflight("http://platform.test", token="t" * 32, client=client)

    with pytest.raises(SourcePreflightUnavailableError):
        preflight(payload())


def test_invalid_authentication_fails_closed_permanently() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(401)))
    preflight = HttpResponseSourcePreflight("http://platform.test", token="t" * 32, client=client)

    with pytest.raises(SourcePreflightRejectedError, match="http_401"):
        preflight(payload())


def test_missing_token_fails_closed() -> None:
    preflight = HttpResponseSourcePreflight("http://platform.test", token="")

    with pytest.raises(SourcePreflightRejectedError, match="token_missing"):
        preflight(payload())
