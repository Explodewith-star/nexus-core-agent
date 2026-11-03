from __future__ import annotations

import httpx

from nexus_channel_wechat.policy import ChatAccessPolicy, PolicyRefresher


class FakeMonotonic:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


def test_empty_policy_means_all_but_deny_still_wins() -> None:
    policy = ChatAccessPolicy(
        allow=frozenset({"wxid_owner"}),
        deny=frozenset({"blocked@chatroom"}),
        empty_means_all=True,
        creator_chat_id="wxid_owner",
    )

    assert policy.allows("wxid_other")
    assert not policy.allows("blocked@chatroom")


def test_refresher_sends_bearer_and_scope_parameters() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "etag": "1|now",
                "allow": ["wxid_allowed"],
                "deny": [],
                "empty_means_all": False,
                "creator_chat_id": "wxid_owner",
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(respond))
    refresher = PolicyRefresher(
        platform_url="http://127.0.0.1:8000",
        tenant_id="t1",
        channel_instance_id="wx-1",
        token="x" * 32,
        fallback_whitelist=(),
        creator_chat_id="wxid_owner",
        client=client,
    )

    policy = refresher.current_policy()

    assert requests[0].headers["authorization"] == f"Bearer {'x' * 32}"
    assert requests[0].url.params["tenant_id"] == "t1"
    assert requests[0].url.params["channel_instance_id"] == "wx-1"
    assert policy.allows("wxid_allowed")
    assert not policy.allows("wxid_other")
    assert policy.allows("wxid_owner")
    client.close()


def test_refresh_failure_uses_cache_then_fails_closed_after_max_staleness() -> None:
    clock = FakeMonotonic()
    responses = iter(
        [
            httpx.Response(
                200,
                json={
                    "etag": "1",
                    "allow": ["wxid_allowed"],
                    "deny": [],
                    "empty_means_all": False,
                    "creator_chat_id": "wxid_owner",
                },
            ),
            httpx.Response(503),
            httpx.Response(503),
        ]
    )
    client = httpx.Client(transport=httpx.MockTransport(lambda _request: next(responses)))
    refresher = PolicyRefresher(
        platform_url="http://127.0.0.1:8000",
        tenant_id="t1",
        channel_instance_id="wx-1",
        token="x" * 32,
        fallback_whitelist=("wxid_fallback",),
        creator_chat_id="wxid_owner",
        refresh_seconds=10,
        max_stale_seconds=20,
        client=client,
        monotonic=clock,
    )

    first = refresher.current_policy()
    assert first.allows("wxid_allowed")

    clock.value = 11
    cached = refresher.current_policy()
    assert cached.allows("wxid_allowed")
    assert not cached.allows("wxid_other")

    clock.value = 22
    stale = refresher.current_policy()
    assert not stale.allows("wxid_allowed")
    assert stale.allows("wxid_owner")
    client.close()


def test_initial_refresh_failure_falls_back_to_env_allowlist() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(503)))
    refresher = PolicyRefresher(
        platform_url="http://127.0.0.1:8000",
        tenant_id="t1",
        channel_instance_id="wx-1",
        token="x" * 32,
        fallback_whitelist=("wxid_fallback",),
        creator_chat_id="wxid_owner",
        client=client,
    )

    policy = refresher.current_policy()

    assert policy.allows("wxid_fallback")
    assert policy.allows("wxid_owner")
    assert not policy.allows("wxid_other")
    client.close()
