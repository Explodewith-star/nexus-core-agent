from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.domain.episode import (
    Episode,
    EpisodeCategory,
    EpisodeVisibility,
    disclosure,
    public_candidate,
    retention,
)

NOW = datetime(2026, 11, 1, 12, tzinfo=UTC)


def episode(
    *, visibility: EpisodeVisibility = EpisodeVisibility.PUBLIC, at: datetime = NOW
) -> Episode:
    return Episode(
        episode_id="e1",
        tenant_id="t1",
        channel_type="wechat",
        channel_instance_id="i1",
        subject_identity_id="identity1",
        subject_channel_user_id="u1",
        conversation_id="c1",
        source_message_id="m1",
        context_message_id=None,
        category=EpisodeCategory.MEAL,
        quote="今晚吃火锅",
        context_quote="",
        event_date=NOW.date(),
        occurred_at=at,
        last_confirmed_at=at,
        confirmations=1,
        visibility=visibility,
    )


@pytest.mark.parametrize(
    "body",
    [
        "今晚吃火锅，别告诉别人",
        "和情人吃火锅",
        "吃饭时说了我的病情",
        "和他吃火锅",
        "工资发了去吃火锅",
        "火锅店门牌是12345678901",
    ],
)
def test_safety_rules_override_model_public_label(body: str) -> None:
    assert not public_candidate(EpisodeCategory.MEAL, body)


def test_ordinary_meal_is_shareable_without_manual_authorization() -> None:
    assert public_candidate(EpisodeCategory.MEAL, "今晚吃火锅")
    # R1（2026-11-16）：群里只说**本会话**里的事。同一句话换到别的群同样不能提
    # ——可公开是"可以对当事人之外的人说"，不是"可以跨群复述"。
    assert disclosure(episode(), requester="u2", direct=False, conversation_id="c1", now=NOW)
    assert not disclosure(episode(), requester="u2", direct=False, conversation_id="group", now=NOW)


def test_third_party_detail_in_direct_chat_only_reaches_ordinary_life() -> None:
    """R2：私聊里提别人，只到"日常"这一档。"""
    ordinary = episode()
    sensitive = replace(ordinary, category=EpisodeCategory.SIGNIFICANT)
    assert disclosure(ordinary, requester="u2", direct=True, conversation_id="c9", now=NOW)
    assert not disclosure(sensitive, requester="u2", direct=True, conversation_id="c9", now=NOW)


def test_private_memory_is_only_visible_in_owners_direct_chat() -> None:
    item = episode(visibility=EpisodeVisibility.PRIVATE)
    assert disclosure(item, requester="u1", direct=True, conversation_id="c2", now=NOW)
    assert not disclosure(item, requester="u1", direct=False, conversation_id="c1", now=NOW)
    assert not disclosure(item, requester="u2", direct=True, conversation_id="c1", now=NOW)


def test_retrieval_does_not_reset_decay_or_restore_expired_events() -> None:
    item = episode()
    assert retention(item, now=NOW + timedelta(days=1)) > retention(
        item, now=NOW + timedelta(days=8)
    )
    assert retention(item, now=NOW + timedelta(days=31)) == 0
    assert not disclosure(
        item, requester="u1", direct=True, conversation_id="c1", now=NOW + timedelta(days=31)
    )


def test_future_events_cannot_be_used_as_evidence() -> None:
    assert not disclosure(
        episode(at=NOW + timedelta(seconds=1)),
        requester="u1",
        direct=True,
        conversation_id="c1",
        now=NOW,
    )
