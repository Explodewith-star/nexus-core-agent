from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.application.episode_memory import EpisodeMemory
from nexus.modules.conversation.application.ports import HistoryMessage, PendingMessage
from nexus.modules.conversation.domain.episode import Episode, EpisodeVisibility
from nexus.modules.conversation.domain.value_objects import ConversationKind
from nexus.shared.application.llm import LlmRequest, LlmResponse, LlmUsage

NOW = datetime(2026, 11, 1, 12, tzinfo=UTC)


def message(body: str, *, user: str = "u1", local_id: str = "m1") -> PendingMessage:
    return PendingMessage(
        message_id=local_id,
        tenant_id="t1",
        workspace_id=None,
        conversation_id="direct",
        channel_type="wechat",
        channel_instance_id="i1",
        conversation_kind=ConversationKind.DIRECT,
        sender_channel_user_id=user,
        occurred_at=NOW,
        channel_sequence=2,
        content={"parts": [{"type": "text", "text": body}]},
    )


QUESTION = HistoryMessage(
    message_id="q1",
    sender_channel_user_id="agent",
    occurred_at=NOW - timedelta(seconds=1),
    content={"parts": [{"type": "text", "text": "晚上吃什么？"}]},
)


class Identity:
    async def resolve(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
    ) -> str:
        return "identity:" + channel_user_id


@dataclass
class Store:
    items: list[Episode] = field(default_factory=list)
    private: bool = False
    usage_calls: int = 0
    scopes: list[tuple[str, ...]] = field(default_factory=list)

    async def record_usage(
        self, item: PendingMessage, response: LlmResponse, *, now: datetime
    ) -> None:
        self.usage_calls += 1

    async def save(self, episode: Episode, *, now: datetime) -> None:
        self.items.append(episode)

    async def candidates(
        self,
        *,
        item: PendingMessage,
        subjects: Sequence[str],
        query: str,
        limit: int,
        current_conversation_only: bool = False,
    ) -> Sequence[tuple[Episode, float]]:
        self.scopes.append(tuple(subjects))
        return tuple((item, 0.0) for item in self.items)

    async def privatize(self, *, item: PendingMessage) -> None:
        self.private = True
        self.items = [replace(row, visibility=EpisodeVisibility.PRIVATE) for row in self.items]

    async def private_context(self, *, item: PendingMessage) -> bool:
        return self.private

    async def release(self, *, item: PendingMessage) -> None:
        self.private = False

    async def cleanup(self, *, tenant_id: str, channel_instance_id: str, now: datetime) -> int:
        return 0

    async def forget(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
    ) -> int:
        count = len(self.items)
        self.items = []
        return count

    async def forget_with_counts(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
        source_message_ids: Sequence[str],
        fragments: Sequence[str],
    ) -> tuple[int, int]:
        related = [
            item
            for item in self.items
            if item.tenant_id == tenant_id
            and item.subject_identity_id == subject_identity_id
            and (
                not predicates
                or "episode" in predicates
                or item.source_message_id in source_message_ids
                or any(
                    fragment in item.quote or fragment in item.context_quote
                    for fragment in fragments
                )
            )
        ]
        self.items = [item for item in self.items if item not in related]
        return (len(related), 0)


class Classifier:
    def __init__(self, *, quote: str = "火锅", days: int = 0, raw: str | None = None) -> None:
        self.requests: list[LlmRequest] = []
        self.raw = raw or json.dumps(
            {"remember": True, "category": "meal", "quote": quote, "days_ago": days, "public": True}
        )

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        return LlmResponse(
            text=self.raw,
            model="deepseek-flash",
            usage=LlmUsage(input_tokens=100, output_tokens=30),
        )


def memory(
    store: Store, classifier: Classifier, *, cross_session_memory_enabled: bool = True
) -> EpisodeMemory:
    return EpisodeMemory(
        store=store,
        identity=Identity(),
        llm=classifier,
        model="deepseek-flash",
        agent_channel_user_id="agent",
        cross_session_memory_enabled=cross_session_memory_enabled,
    )


@pytest.mark.parametrize(
    "body",
    ["[表情]", "[图片]", "[链接]", "[视频]", "[语音]", "[文件]", "[图片] [表情]"],
)
async def test_unreadable_placeholders_do_not_call_classifier(body: str) -> None:
    store, classifier = Store(), Classifier()
    await memory(store, classifier).observe(message(body), history=[QUESTION], now=NOW)
    assert classifier.requests == []
    assert store.usage_calls == 0
    assert store.items == []


async def test_placeholder_with_real_text_keeps_user_evidence() -> None:
    store, classifier = Store(), Classifier(quote="今晚吃火锅")
    await memory(store, classifier).observe(message("[图片] 今晚吃火锅"), history=[], now=NOW)
    assert len(classifier.requests) == 1
    assert "[图片]" not in classifier.requests[0].messages[-1].content
    assert "今晚吃火锅" in store.items[0].quote


async def test_short_answer_with_question_is_recalled_across_sessions() -> None:
    store, classifier = Store(), Classifier()
    service = memory(store, classifier)
    await service.observe(message("火锅"), history=[QUESTION], now=NOW)
    group = replace(
        message("我晚上吃的什么？", local_id="g1"),
        conversation_id="group",
        conversation_kind=ConversationKind.GROUP,
        occurred_at=NOW + timedelta(minutes=1),
    )
    result = await service.recall(group, now=group.occurred_at)
    assert len(store.items) == 1
    assert store.items[0].context_message_id == "q1"
    assert store.items[0].visibility is EpisodeVisibility.PUBLIC
    assert "火锅" in result.text
    assert "晚上吃什么" in result.evidence[0].text
    assert result.evidence[0].ref.startswith("episode:")
    assert store.usage_calls == 1


async def test_cross_session_switch_preserves_local_episode_recall() -> None:
    store = Store()
    service = memory(store, Classifier(), cross_session_memory_enabled=False)
    await service.observe(message("火锅"), history=[QUESTION], now=NOW)
    followup = message("我晚上吃的什么？", local_id="g1")

    local = await service.recall(followup, now=NOW)
    external = await service.recall(replace(followup, conversation_id="group"), now=NOW)

    assert "火锅" in local.text
    assert not external.evidence


async def test_unknown_short_answer_is_rejected() -> None:
    store = Store()
    await memory(store, Classifier()).observe(message("火锅"), history=[], now=NOW)
    assert store.items == []


@pytest.mark.parametrize("body", ["他今晚吃火锅", "他说我今晚吃火锅", "“我今晚吃火锅”"])
async def test_reported_and_other_person_sources_are_not_saved(body: str) -> None:
    store, classifier = Store(), Classifier(quote="火锅")
    await memory(store, classifier).observe(message(body), history=[QUESTION], now=NOW)
    assert store.items == []
    assert classifier.requests == []


async def test_agent_self_report_never_enters_user_memory() -> None:
    store, classifier = Store(), Classifier()
    await memory(store, classifier).observe(
        message("今晚吃火锅", user="agent"), history=[], now=NOW
    )
    assert store.items == []
    assert classifier.requests == []


@pytest.mark.parametrize(
    "raw",
    [
        "not-json",
        '{"remember":true,"quote":"火锅","category":"unknown","days_ago":0,"public":true}',
        '{"remember":true,"quote":"不存在","category":"meal","days_ago":0,"public":true}',
        '{"remember":true,"quote":"火锅","category":"meal","days_ago":1,"public":true}',
    ],
)
async def test_classifier_failures_do_not_create_success_shaped_memories(raw: str) -> None:
    store = Store()
    await memory(store, Classifier(raw=raw)).observe(message("火锅"), history=[QUESTION], now=NOW)
    assert store.items == []
    assert store.usage_calls == 1


async def test_secret_declaration_blocks_previously_public_events() -> None:
    store = Store()
    service = memory(store, Classifier(quote="今晚吃火锅"))
    await service.observe(message("今晚吃火锅"), history=[], now=NOW)
    await service.protect(message("刚说的别告诉别人", local_id="secret"))
    group = replace(
        message("我晚饭吃了啥", local_id="g1"),
        conversation_id="group",
        conversation_kind=ConversationKind.GROUP,
        occurred_at=NOW + timedelta(minutes=1),
    )
    assert not (await service.recall(group, now=group.occurred_at)).evidence
    direct = replace(group, conversation_id="direct2", conversation_kind=ConversationKind.DIRECT)
    assert (await service.recall(direct, now=direct.occurred_at)).evidence


async def test_privacy_marker_outside_extracted_fragment_is_preserved() -> None:
    store = Store()
    service = memory(store, Classifier(quote="火锅"))
    await service.observe(message("今晚吃火锅，不要告诉别人"), history=[], now=NOW)
    assert store.items[0].visibility is EpisodeVisibility.PRIVATE
    assert "不要告诉别人" in store.items[0].quote


async def test_identifiers_are_redacted_before_classification_and_storage() -> None:
    store, classifier = Store(), Classifier(quote="火锅")
    await memory(store, classifier).observe(
        message("今晚吃火锅，手机号13812345678"), history=[], now=NOW
    )
    assert store.items[0].visibility is EpisodeVisibility.PRIVATE
    assert "13812345678" not in store.items[0].quote
    assert "13812345678" not in classifier.requests[0].messages[-1].content


async def test_low_information_does_not_spend_a_classifier_call() -> None:
    store, classifier = Store(), Classifier(quote="嗯")
    await memory(store, classifier).observe(message("嗯"), history=[], now=NOW)
    assert classifier.requests == []


async def test_release_only_affects_future_events_not_previously_private_ones() -> None:
    store = Store()
    service = memory(store, Classifier(quote="今晚吃火锅"))
    await service.observe(message("今晚吃火锅"), history=[], now=NOW)
    await service.protect(message("别告诉别人", local_id="secret"))
    await service.protect(message("解除保密", local_id="release"))
    assert not store.private
    assert store.items[0].visibility is EpisodeVisibility.PRIVATE


async def test_third_party_only_gets_public_events_for_unambiguous_mentioned_subject() -> None:
    store = Store()
    service = memory(store, Classifier(quote="今晚吃火锅"))
    await service.observe(message("今晚吃火锅"), history=[], now=NOW)
    requester = replace(
        message("他晚上吃什么", user="u2", local_id="g1"),
        conversation_id="group",
        conversation_kind=ConversationKind.GROUP,
        occurred_at=NOW + timedelta(minutes=1),
    )
    assert not (await service.recall(requester, now=requester.occurred_at)).evidence
    requester = replace(
        requester,
        content={
            "parts": [{"type": "text", "text": "他晚上吃什么"}],
            "mentions": [{"kind": "user", "channel_user_id": "u1"}],
        },
    )
    # R1（2026-11-16 收紧）：他在**私聊**说的"今晚吃火锅"，不能在群里被复述给
    # 第三方听。即便这句话当时判成了 PUBLIC，可公开也 ≠ 可以跨群转述别人的话。
    result = await service.recall(requester, now=requester.occurred_at)
    assert not result.evidence
    assert store.scopes[-1] == ("u2", "u1")

    # 同一句话如果是在**这个群**里说的，就可以（第三方在场，本来就在场听到了）。
    store.items = [replace(item, conversation_id="group") for item in store.items]
    assert (await service.recall(requester, now=requester.occurred_at)).evidence

    # PRIVATE 连本群都不能提。
    store.items = [replace(item, visibility=EpisodeVisibility.PRIVATE) for item in store.items]
    assert not (await service.recall(requester, now=requester.occurred_at)).evidence


@pytest.mark.parametrize(
    "retrieval_request",
    [
        replace(message("晚饭吃什么", local_id="m2"), tenant_id="other"),
        replace(message("晚饭吃什么", local_id="m2"), channel_instance_id="other"),
        replace(message("晚饭吃什么", local_id="m2"), channel_type="other"),
    ],
)
async def test_unsafe_repository_candidates_still_cannot_cross_scope(
    retrieval_request: PendingMessage,
) -> None:
    store = Store()
    service = memory(store, Classifier(quote="今晚吃火锅"))
    await service.observe(message("今晚吃火锅"), history=[], now=NOW)
    request = replace(retrieval_request, occurred_at=NOW + timedelta(minutes=1))
    assert not (await service.recall(request, now=request.occurred_at)).evidence


async def test_retrieval_neither_refreshes_retention_nor_forgets_temporal_origin() -> None:
    store = Store()
    service = memory(store, Classifier(quote="昨天吃火锅", days=1))
    await service.observe(message("昨天吃火锅"), history=[], now=NOW)
    original = store.items[0]
    query = replace(message("晚饭吃什么", local_id="m2"), occurred_at=NOW + timedelta(days=2))
    result = await service.recall(query, now=query.occurred_at)
    assert "2026-10-31" in result.text
    assert store.items[0] == original
    query = replace(query, occurred_at=NOW + timedelta(days=31))
    assert not (await service.recall(query, now=query.occurred_at)).evidence
