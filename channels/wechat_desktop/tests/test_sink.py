from __future__ import annotations

import httpx

from nexus_channel_wechat.sink import HttpSink


def test_http_sink_authenticates_channel_event_posts() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    client = httpx.Client(transport=httpx.MockTransport(respond))
    sink = HttpSink(
        "http://127.0.0.1:8000",
        client=client,
        internal_api_token="x" * 32,
    )

    assert sink.emit({"event_id": "evt-1"})
    assert requests[0].headers["authorization"] == f"Bearer {'x' * 32}"
    client.close()
