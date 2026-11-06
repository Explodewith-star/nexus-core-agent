from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.domain.world_state import (
    MAX_PENDING_QUESTIONS,
    AgentActed,
    AgentQuestionAsked,
    ConversationState,
    MessageObserved,
    PendingQuestion,
    StateChange,
    active_pending_questions,
    reduce,
)
from nexus.shared.domain.errors import InvalidValueError

T0 = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
EMPTY = ConversationState()


def test_group_pause_round_trip_and_old_snapshots_are_supported() -> None:
    state = ConversationState(group_paused_until=T0 + timedelta(minutes=30))
    assert ConversationState.from_dict(state.to_dict()) == state
    assert ConversationState.from_dict({}).group_paused_until is None
    observed = reduce(state, MessageObserved(message_id="m1", channel_user_id="u1", occurred_at=T0))
    assert observed.group_paused_until == state.group_paused_until


def message(
    message_id: str,
    *,
    at: datetime = T0,
    user: str = "u1",
    addressed: bool = False,
    thread: str = "thread-1",
    text: str | None = None,
) -> MessageObserved:
    return MessageObserved(
        message_id=message_id,
        channel_user_id=user,
        occurred_at=at,
        addressed_to_agent=addressed,
        thread_key=thread,
        text=text,
    )


def fold(*changes: StateChange) -> ConversationState:
    state = EMPTY
    for change in changes:
        state = reduce(state, change)
    return state


def test_first_message_starts_thread() -> None:
    state = fold(message("m1", text="hi"))

    assert state.active_thread is not None
    assert state.active_thread.thread_key == "thread-1"
    assert state.active_thread.message_count == 1
    assert state.active_thread.last_message_at == T0


def test_same_thread_increments_count() -> None:
    state = fold(message("m1"), message("m2", at=T0 + timedelta(seconds=1)))

    assert state.active_thread is not None
    assert state.active_thread.message_count == 2


def test_newer_other_thread_resets_count() -> None:
    state = fold(
        message("m1"),
        message("m2", at=T0 + timedelta(seconds=1), thread="thread-2"),
    )

    assert state.active_thread is not None
    assert state.active_thread.thread_key == "thread-2"
    assert state.active_thread.message_count == 1


def test_older_message_does_not_move_thread_backwards() -> None:
    later = T0 + timedelta(minutes=5)
    state = fold(message("m2", at=later), message("m1", at=T0, thread="thread-old"))

    assert state.active_thread is not None
    assert state.active_thread.last_message_at == later
    assert state.active_thread.thread_key == "thread-1"


def test_duplicate_message_is_ignored() -> None:
    once = fold(message("m1", addressed=True))
    twice = fold(message("m1", addressed=True), message("m1", addressed=True))

    assert once == twice
    assert once.active_thread is not None
    assert once.active_thread.message_count == 1
    assert len(once.pending_questions) == 1


def test_addressed_message_becomes_pending_question() -> None:
    state = fold(message("m1", addressed=True, text="在吗"))

    assert len(state.pending_questions) == 1
    assert state.pending_questions[0].message_id == "m1"
    assert state.pending_questions[0].text == "在吗"


def test_confirmed_agent_question_authorizes_one_bounded_same_speaker_reply() -> None:
    asked_at = T0 + timedelta(minutes=5)
    state = reduce(
        EMPTY,
        AgentQuestionAsked(
            message_id="agent-question",
            channel_user_id="u1",
            asked_at=asked_at,
        ),
    )

    active = active_pending_questions(
        state,
        channel_user_id="u1",
        now=asked_at + timedelta(seconds=1),
        window=timedelta(minutes=10),
    )
    assert tuple(item.message_id for item in active) == ("agent-question",)
    assert active[0].text is None

    answered = reduce(
        state,
        AgentActed(
            kind="reply",
            occurred_at=asked_at + timedelta(seconds=2),
            target_message_id="user-answer",
            answered_message_ids=("agent-question",),
        ),
    )
    assert answered.pending_questions == ()


def test_agent_reply_removes_matching_question() -> None:
    state = fold(
        message("m1", addressed=True),
        message("m2", at=T0 + timedelta(seconds=1), user="u2"),
        AgentActed(kind="reply", occurred_at=T0 + timedelta(seconds=2), target_message_id="m1"),
    )

    assert state.pending_questions == ()
    assert state.last_agent_action is not None
    assert state.last_agent_action.kind == "reply"


def test_agent_reply_resolves_batch_questions_without_losing_primary_target() -> None:
    state = fold(
        message("question-1", addressed=True),
        message("question-2", at=T0 + timedelta(seconds=1), addressed=True),
    )

    state = reduce(
        state,
        AgentActed(
            kind="reply",
            occurred_at=T0 + timedelta(seconds=2),
            target_message_id="reply-target",
            answered_message_ids=("question-1", "question-2"),
        ),
    )

    assert state.pending_questions == ()
    assert state.last_agent_action is not None
    assert state.last_agent_action.target_message_id == "reply-target"


def test_agent_reply_without_target_keeps_questions() -> None:
    state = fold(
        message("m1", addressed=True),
        AgentActed(kind="reply", occurred_at=T0 + timedelta(seconds=2)),
    )

    assert len(state.pending_questions) == 1


def test_out_of_order_agent_action_does_not_overwrite_action() -> None:
    later = T0 + timedelta(minutes=10)
    state = fold(
        message("m1", addressed=True),
        AgentActed(kind="reply", occurred_at=later),
        AgentActed(kind="react", occurred_at=T0),
    )

    assert state.last_agent_action is not None
    assert state.last_agent_action.kind == "reply"
    assert state.last_agent_action.occurred_at == later


def test_out_of_order_agent_action_still_answers_question() -> None:
    later = T0 + timedelta(minutes=10)
    state = fold(
        message("m1", addressed=True),
        AgentActed(kind="reply", occurred_at=later),
        AgentActed(kind="reply", occurred_at=T0, target_message_id="m1"),
    )

    assert state.pending_questions == ()
    assert state.last_agent_action is not None
    assert state.last_agent_action.occurred_at == later


def test_pending_questions_are_capped_and_oldest_dropped() -> None:
    state = EMPTY
    for index in range(MAX_PENDING_QUESTIONS + 5):
        state = reduce(
            state,
            message(f"m{index:03d}", at=T0 + timedelta(seconds=index), addressed=True),
        )

    assert len(state.pending_questions) == MAX_PENDING_QUESTIONS
    assert state.pending_questions[0].message_id == "m005"


def test_active_pending_questions_are_bounded_by_speaker_and_age() -> None:
    state = ConversationState(
        pending_questions=(
            PendingQuestion(
                message_id="current",
                channel_user_id="u1",
                asked_at=T0,
            ),
            PendingQuestion(
                message_id="other",
                channel_user_id="u2",
                asked_at=T0,
            ),
            PendingQuestion(
                message_id="expired",
                channel_user_id="u1",
                asked_at=T0 - timedelta(minutes=11),
            ),
        )
    )

    active = active_pending_questions(
        state,
        channel_user_id="u1",
        now=T0 + timedelta(minutes=10),
    )

    assert tuple(question.message_id for question in active) == ("current",)


def test_outdated_questions_expire_on_the_next_observation() -> None:
    state = fold(
        message("old-question", addressed=True),
        message("later-message", at=T0 + timedelta(minutes=11)),
    )

    assert state.pending_questions == ()


def test_state_round_trips_through_dict() -> None:
    state = fold(
        message("m1", addressed=True, text="在吗"),
        AgentActed(kind="reply", occurred_at=T0 + timedelta(seconds=5)),
    )

    restored = ConversationState.from_dict(state.to_dict())

    assert restored == state


def test_state_rejects_duplicate_pending_ids() -> None:
    from nexus.modules.conversation.domain.world_state import PendingQuestion

    duplicate = PendingQuestion(message_id="m1", channel_user_id="u1", asked_at=T0)

    with pytest.raises(InvalidValueError):
        ConversationState(pending_questions=(duplicate, duplicate))
