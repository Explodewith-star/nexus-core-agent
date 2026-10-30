from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.domain.conversation import Conversation, ReceiveOutcome
from nexus.modules.conversation.domain.value_objects import (
    ConversationKind,
    ConversationScope,
    IncomingMessage,
)
from nexus.shared.domain.errors import InvalidValueError, ScopeMismatchError

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)

SCOPE = ConversationScope(
    tenant_id="t1",
    workspace_id="w1",
    channel_type="wechat_desktop",
    channel_instance_id="wx-1",
)


def make_conversation(
    *,
    message_count: int = 0,
    last_sequence: int | None = None,
    last_activity_at: datetime | None = None,
    version: int = 0,
    title: str | None = None,
    scope: ConversationScope = SCOPE,
) -> Conversation:
    return Conversation(
        "conv-1",
        scope=scope,
        kind=ConversationKind.GROUP,
        title=title,
        message_count=message_count,
        last_sequence=last_sequence,
        last_activity_at=last_activity_at,
        version=version,
    )


def make_message(
    *, message_id: str = "m1", sequence: int | None = 1, at: datetime = NOW
) -> IncomingMessage:
    return IncomingMessage(
        message_id=message_id,
        sender_channel_user_id="u1",
        occurred_at=at,
        channel_sequence=sequence,
    )


def test_receive_advances_sequence_and_counts() -> None:
    conversation = make_conversation()

    outcome = conversation.receive(make_message(sequence=10), now=NOW)

    assert outcome is ReceiveOutcome.ACCEPTED
    assert conversation.message_count == 1
    assert conversation.last_sequence == 10
    assert conversation.last_activity_at == NOW
    assert conversation.pending_event_count == 1


def test_out_of_order_does_not_advance_sequence_but_still_counts() -> None:
    conversation = make_conversation()

    conversation.receive(make_message(message_id="m10", sequence=10), now=NOW)
    outcome = conversation.receive(make_message(message_id="m5", sequence=5), now=NOW)

    assert outcome is ReceiveOutcome.OUT_OF_ORDER
    assert conversation.last_sequence == 10
    assert conversation.message_count == 2


def test_equal_sequence_is_treated_as_out_of_order() -> None:
    conversation = make_conversation()

    conversation.receive(make_message(sequence=7), now=NOW)
    outcome = conversation.receive(make_message(message_id="m2", sequence=7), now=NOW)

    assert outcome is ReceiveOutcome.OUT_OF_ORDER
    assert conversation.last_sequence == 7


def test_messages_without_sequence_never_move_last_sequence() -> None:
    conversation = make_conversation()

    conversation.receive(make_message(sequence=None), now=NOW)

    assert conversation.last_sequence is None
    assert conversation.message_count == 1


def test_last_activity_never_goes_backwards() -> None:
    conversation = make_conversation()
    later = NOW + timedelta(minutes=5)
    earlier = NOW - timedelta(minutes=5)

    conversation.receive(make_message(message_id="m2", sequence=2, at=later), now=NOW)
    conversation.receive(make_message(message_id="m1", sequence=1, at=earlier), now=NOW)

    assert conversation.last_activity_at == later


def test_scope_mismatch_is_rejected() -> None:
    conversation = make_conversation()
    other = ConversationScope(
        tenant_id="t1",
        workspace_id="w1",
        channel_type="wechat_desktop",
        channel_instance_id="wx-2",
    )

    with pytest.raises(ScopeMismatchError):
        conversation.assert_scope(other)


def test_same_scope_is_accepted() -> None:
    make_conversation().assert_scope(SCOPE)


def test_negative_sequence_is_invalid() -> None:
    with pytest.raises(InvalidValueError):
        make_conversation().receive(make_message(sequence=-1), now=NOW)


def test_empty_conversation_id_is_invalid() -> None:
    with pytest.raises(InvalidValueError):
        Conversation("", scope=SCOPE, kind=ConversationKind.DIRECT)


def test_negative_message_count_is_invalid() -> None:
    with pytest.raises(InvalidValueError):
        make_conversation(message_count=-1)


def test_rehydrated_state_is_preserved() -> None:
    conversation = make_conversation(
        message_count=42,
        last_sequence=99,
        last_activity_at=NOW,
        version=3,
        title="测试群",
    )

    assert conversation.message_count == 42
    assert conversation.last_sequence == 99
    assert conversation.version == 3
    assert conversation.title == "测试群"
    assert conversation.pending_event_count == 0
