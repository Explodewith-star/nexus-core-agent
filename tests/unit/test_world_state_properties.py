"""World State reducer 的属性测试。

证明 P2 的核心验收标准：

1. 任意事件序列都不会让 reducer 崩溃；
2. **同一序列重放多次，结果完全一致**（可重放）；
3. **同一事件重复应用是幂等的**（至少一次投递安全）；
4. 不变量在任何序列下都成立（有界性）。
"""

from __future__ import annotations

from datetime import UTC

from hypothesis import given, settings
from hypothesis import strategies as st

from nexus.modules.conversation.domain.world_state import (
    MAX_PENDING_QUESTIONS,
    MAX_SEEN_MESSAGE_IDS,
    AgentActed,
    ConversationState,
    MessageObserved,
    StateChange,
    reduce,
)

MESSAGE_IDS = st.text(alphabet="abcdefghij", min_size=1, max_size=4)
THREAD_KEYS = st.sampled_from(["thread-1", "thread-2", "thread-3"])
USERS = st.sampled_from(["u1", "u2", "u3"])
TIMES = st.datetimes(timezones=st.just(UTC))


@st.composite
def state_changes(draw: st.DrawFn) -> StateChange:
    if draw(st.booleans()):
        return MessageObserved(
            message_id=draw(MESSAGE_IDS),
            channel_user_id=draw(USERS),
            occurred_at=draw(TIMES),
            addressed_to_agent=draw(st.booleans()),
            thread_key=draw(THREAD_KEYS),
            text=draw(st.none() | st.text(max_size=10)),
        )
    return AgentActed(
        kind=draw(st.sampled_from(["reply", "react", "no_reply"])),
        occurred_at=draw(TIMES),
        target_message_id=draw(st.none() | MESSAGE_IDS),
    )


def fold(changes: list[StateChange]) -> ConversationState:
    state = ConversationState()
    for change in changes:
        state = reduce(state, change)
    return state


@settings(max_examples=200)
@given(st.lists(state_changes(), max_size=40))
def test_reducer_never_raises(changes: list[StateChange]) -> None:
    fold(changes)


@settings(max_examples=200)
@given(st.lists(state_changes(), max_size=40))
def test_replay_is_deterministic(changes: list[StateChange]) -> None:
    assert fold(changes) == fold(changes)


@settings(max_examples=200)
@given(st.lists(state_changes(), max_size=40))
def test_bounds_always_hold(changes: list[StateChange]) -> None:
    state = fold(changes)

    assert len(state.pending_questions) <= MAX_PENDING_QUESTIONS
    assert len(state.seen_message_ids) <= MAX_SEEN_MESSAGE_IDS
    assert len({question.message_id for question in state.pending_questions}) == len(
        state.pending_questions
    )


@settings(max_examples=200)
@given(st.lists(state_changes(), max_size=20), state_changes())
def test_reapplying_same_change_is_idempotent(
    changes: list[StateChange], change: StateChange
) -> None:
    state = fold(changes)

    once = reduce(state, change)
    twice = reduce(once, change)

    assert once == twice


@settings(max_examples=100)
@given(st.lists(state_changes(), max_size=20))
def test_state_round_trips_through_json_dict(changes: list[StateChange]) -> None:
    state = fold(changes)

    assert ConversationState.from_dict(state.to_dict()) == state
