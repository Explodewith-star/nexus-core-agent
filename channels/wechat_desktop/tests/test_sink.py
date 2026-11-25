"""通道事件出口：成功 / 可重投 / 被拒绝，必须是三态。

2026-11-25 教训：``emit`` 只返回 bool 时，超时与 409 冲突都被上层当成
"这条不要了"，一天丢 3 条消息（平台永远不知道有人说过话）。
"""

from __future__ import annotations

import httpx

from nexus_channel_wechat.sink import EmitResult, HttpSink


def _sink(handler: object, *, token: str = "x" * 32) -> HttpSink:
    client = httpx.Client(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]
    return HttpSink("http://127.0.0.1:8000", client=client, internal_api_token=token)


def test_http_sink_authenticates_channel_event_posts() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    sink = _sink(respond)

    assert sink.emit({"event_id": "evt-1"}) is EmitResult.ACCEPTED
    assert requests[0].headers["authorization"] == f"Bearer {'x' * 32}"
    sink._client.close()


def test_transport_timeout_is_retryable() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    assert _sink(fail).emit({"event_id": "evt-1"}) is EmitResult.RETRYABLE


def test_concurrency_conflict_is_retryable() -> None:
    """409 是"会话被其他事务修改"，等一拍就能过——实测就是这样丢的消息。"""

    def conflict(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"detail": {"code": "concurrency_conflict"}})

    assert _sink(conflict).emit({"event_id": "evt-1"}) is EmitResult.RETRYABLE


def test_semantic_4xx_is_rejected_not_retried() -> None:
    """请求本身不合法，重投一万次也一样。"""

    def bad(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"detail": "bad payload"})

    assert _sink(bad).emit({"event_id": "evt-1"}) is EmitResult.REJECTED
