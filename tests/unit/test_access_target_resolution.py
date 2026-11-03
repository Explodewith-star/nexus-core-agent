from __future__ import annotations

import json

import httpx
import pytest

from nexus.bootstrap.access import AccessTargetResolver, ChannelContactTargetResolver
from nexus.modules.access.application.admin_commands import (
    ChatTarget,
    TargetLookupUnavailableError,
)
from nexus.modules.access.domain.scope import ChatKind

TOKEN = "t" * 32


class FixedTargets:
    def __init__(self, targets: tuple[ChatTarget, ...]) -> None:
        self._targets = targets

    async def find_by_name(
        self, *, tenant_id: str, channel_instance_id: str, name: str
    ) -> tuple[ChatTarget, ...]:
        return self._targets


async def test_channel_lookup_sends_exact_query_with_scope_and_bearer() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "targets": [
                    {
                        "chat_id": "wxid_mother",
                        "display_name": "妈妈",
                        "wechat_id": "mother-account",
                        "kind": "direct",
                    }
                ]
            },
        )

    resolver = ChannelContactTargetResolver(
        url="http://lookup.test/internal/access/resolve-target",
        token=TOKEN,
        transport=httpx.MockTransport(handle),
    )

    matches = await resolver.find_by_name(
        tenant_id="t1",
        channel_instance_id="wx-1",
        name="mother-account",
    )

    assert len(requests) == 1
    assert requests[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert json.loads(requests[0].content) == {
        "tenant_id": "t1",
        "channel_instance_id": "wx-1",
        "query": "mother-account",
    }
    assert matches == (
        ChatTarget(
            chat_id="wxid_mother",
            kind=ChatKind.DIRECT,
            display_name="妈妈",
            wechat_id="mother-account",
        ),
    )


async def test_channel_lookup_failure_is_not_converted_to_no_match() -> None:
    resolver = ChannelContactTargetResolver(
        url="http://lookup.test/internal/access/resolve-target",
        token=TOKEN,
        transport=httpx.MockTransport(lambda _request: httpx.Response(503)),
    )

    with pytest.raises(TargetLookupUnavailableError):
        await resolver.find_by_name(
            tenant_id="t1",
            channel_instance_id="wx-1",
            name="mother",
        )


async def test_hybrid_target_resolver_merges_and_enriches_matches() -> None:
    local = FixedTargets(
        (
            ChatTarget(
                chat_id="wxid_mother",
                kind=ChatKind.DIRECT,
                display_name="妈妈",
            ),
        )
    )
    remote = FixedTargets(
        (
            ChatTarget(
                chat_id="wxid_mother",
                kind=ChatKind.DIRECT,
                display_name="妈妈",
                wechat_id="mother-account",
            ),
            ChatTarget(
                chat_id="wxid_other",
                kind=ChatKind.DIRECT,
                display_name="Mother",
                wechat_id="other-account",
            ),
        )
    )
    resolver = AccessTargetResolver(local, remote)

    matches = await resolver.find_by_name(
        tenant_id="t1",
        channel_instance_id="wx-1",
        name="mother",
    )

    assert len(matches) == 2
    by_id = {match.chat_id: match for match in matches}
    assert by_id["wxid_mother"].wechat_id == "mother-account"
    assert by_id["wxid_other"].wechat_id == "other-account"
