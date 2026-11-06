from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from nexus.modules.conversation.domain.autonomy import AutonomyBudget, AutonomyRules
from nexus.modules.conversation.domain.participation import (
    CONTINUATION_MAX_TURNS,
    CONTINUATION_WINDOW,
    ParticipationConfig,
    ParticipationPolicy,
    ParticipationReason,
    ParticipationSignal,
    TurnContext,
)
from nexus.modules.conversation.domain.quiet_hours import QuietHours
from nexus.modules.conversation.domain.send_quota import QuotaReason, SendQuotaDecision
from nexus.modules.conversation.domain.world_state import AgentAction, ConversationState

NOW = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)
DIRECTED = (
    ({"is_direct_message": True}, ParticipationReason.DIRECT_MESSAGE),
    ({"mentioned": True}, ParticipationReason.DIRECT_MENTION),
    ({"replies_to_agent": True}, ParticipationReason.REPLY_TO_AGENT),
    ({"addressed_to_agent": True}, ParticipationReason.DIRECT_QUESTION),
)


def _context(blocker: str) -> tuple[ParticipationConfig, ConversationState, datetime, TurnContext]:
    if blocker == "pause":
        return (
            ParticipationConfig(),
            ConversationState(group_paused_until=NOW + timedelta(minutes=30)),
            NOW,
            TurnContext(),
        )
    if blocker == "quiet":
        return (
            ParticipationConfig(quiet_hours=QuietHours(start_hour=22, end_hour=7)),
            ConversationState(),
            NOW.replace(hour=23),
            TurnContext(),
        )
    if blocker == "cooldown":
        return (
            ParticipationConfig(),
            ConversationState(last_agent_action=AgentAction(kind="reply", occurred_at=NOW)),
            NOW + timedelta(seconds=1),
            TurnContext(),
        )
    return (
        ParticipationConfig(),
        ConversationState(),
        NOW,
        TurnContext(
            last_agent_reply_at=NOW,
            partner_id="u1",
            consecutive_agent_replies=CONTINUATION_MAX_TURNS,
        ),
    )


@pytest.mark.parametrize("blocker", ("pause", "quiet", "cooldown", "turn_limit"))
@pytest.mark.parametrize(("overrides", "reason"), DIRECTED)
def test_explicit_directed_messages_override_soft_session_boundaries(
    blocker: str,
    overrides: dict[str, bool],
    reason: ParticipationReason,
) -> None:
    config, state, now, turn = _context(blocker)
    signal = ParticipationSignal(
        message_id="current",
        occurred_at=now,
        sender_id="u1",
        text="接着刚才的问题说",
        **overrides,
    )

    decision = ParticipationPolicy(config).decide(
        signal, state, AutonomyBudget.full(now, AutonomyRules(max_energy=100)), now, turn=turn
    )

    assert decision.should_reply
    assert decision.reason is reason


@pytest.mark.parametrize(("overrides", "_expected"), DIRECTED)
def test_send_quota_remains_hard_even_for_directed_obligations(
    overrides: dict[str, bool], _expected: ParticipationReason
) -> None:
    now = NOW
    quota = SendQuotaDecision(
        allowed=False,
        reason=QuotaReason.HOURLY_LIMIT,
        used_hourly=5,
        used_daily=5,
        limit=5,
    )

    decision = ParticipationPolicy().decide(
        ParticipationSignal(
            message_id="current",
            occurred_at=now,
            sender_id="u1",
            text="继续",
            **cast(dict[str, Any], overrides),
        ),
        ConversationState(),
        AutonomyBudget.full(now, AutonomyRules(max_energy=100)),
        now,
        quota=quota,
    )

    assert not decision.should_reply
    assert decision.reason is ParticipationReason.QUOTA_EXCEEDED


@pytest.mark.parametrize(
    "overrides",
    (
        {},
        {"interest_score": 1.0},
        {"nudged": True},
        {"mentions_other": True, "interest_score": 1.0},
    ),
)
def test_group_pause_blocks_undirected_interest_nudges_and_other_recipients(
    overrides: dict[str, object],
) -> None:
    config, state, now, _ = _context("pause")
    signal = ParticipationSignal(
        message_id="current",
        occurred_at=now,
        sender_id="u1",
        text="继续",
        **cast(dict[str, Any], overrides),
    )

    decision = ParticipationPolicy(config).decide(
        signal, state, AutonomyBudget.full(now, AutonomyRules(max_energy=100)), now
    )

    assert not decision.should_reply
    assert decision.reason is ParticipationReason.GROUP_PAUSED


@pytest.mark.parametrize(
    "overrides",
    (
        {},
        {"interest_score": 1.0},
        {"text": "嗯"},
        {"sender_id": "u1", "interest_score": 1.0},
    ),
)
def test_quiet_hours_block_undirected_messages_and_interests(
    overrides: dict[str, object],
) -> None:
    config, state, now, turn = _context("quiet")
    values: dict[str, object] = {
        "message_id": "current",
        "occurred_at": now,
        "sender_id": "u2",
        "text": "接着刚才的话题",
    }
    values.update(overrides)
    signal = ParticipationSignal(**values)  # type: ignore[arg-type]

    decision = ParticipationPolicy(config).decide(
        signal,
        state,
        AutonomyBudget.full(now, AutonomyRules(max_energy=100)),
        now,
        turn=turn,
    )

    assert not decision.should_reply
    assert decision.reason is ParticipationReason.QUIET_HOURS


@pytest.mark.parametrize(
    "overrides",
    (
        {},
        {"interest_score": 1.0},
        {"text": "嗯"},
        {"sender_id": "u2", "interest_score": 1.0},
    ),
)
def test_cooldown_blocks_undirected_messages_and_interests(
    overrides: dict[str, object],
) -> None:
    config, state, now, turn = _context("cooldown")
    values: dict[str, object] = {
        "message_id": "current",
        "occurred_at": now,
        "sender_id": "u2",
        "text": "接着刚才的话题",
    }
    values.update(overrides)
    signal = ParticipationSignal(**values)  # type: ignore[arg-type]

    decision = ParticipationPolicy(config).decide(
        signal,
        state,
        AutonomyBudget.full(now, AutonomyRules(max_energy=100)),
        now,
        turn=turn,
    )

    assert not decision.should_reply
    assert decision.reason is ParticipationReason.COOLDOWN


@pytest.mark.parametrize(
    "overrides",
    (
        {"sender_id": "u1"},
        {"sender_id": "u1", "interest_score": 1.0},
        {"sender_id": "u1", "text": "嗯"},
        {"sender_id": "u1", "interest_score": 1.0, "mentions_other": False},
    ),
)
def test_continuation_limit_never_restarts_as_ambient_interest(
    overrides: dict[str, object],
) -> None:
    config, state, now, turn = _context("turn_limit")
    values: dict[str, object] = {
        "message_id": "current",
        "occurred_at": now,
        "text": "接着刚才的话题",
    }
    values.update(overrides)
    signal = ParticipationSignal(**values)  # type: ignore[arg-type]

    decision = ParticipationPolicy(config).decide(
        signal,
        state,
        AutonomyBudget.full(now, AutonomyRules(max_energy=100)),
        now,
        turn=turn,
    )

    assert not decision.should_reply
    assert decision.reason is ParticipationReason.CONTINUATION_LIMIT


@pytest.mark.parametrize(
    ("speaker", "elapsed", "count", "expected"),
    (
        ("u1", CONTINUATION_WINDOW, CONTINUATION_MAX_TURNS - 1, True),
        ("u1", CONTINUATION_WINDOW - timedelta(seconds=1), 1, True),
        ("u1", CONTINUATION_WINDOW + timedelta(seconds=1), 1, False),
        ("u2", timedelta(seconds=1), 1, False),
        ("u1", timedelta(seconds=1), CONTINUATION_MAX_TURNS, False),
    ),
)
def test_continuation_obligation_has_exact_speaker_time_and_turn_bounds(
    speaker: str,
    elapsed: timedelta,
    count: int,
    expected: bool,
) -> None:
    now = NOW + elapsed
    config = ParticipationConfig()
    context = TurnContext(
        last_agent_reply_at=NOW,
        partner_id="u1",
        consecutive_agent_replies=count,
    )
    decision = ParticipationPolicy(config).decide(
        ParticipationSignal(message_id="current", occurred_at=now, sender_id=speaker, text="继续"),
        ConversationState(),
        AutonomyBudget.full(now, AutonomyRules(max_energy=100)),
        now,
        turn=context,
    )

    assert decision.should_reply is expected
    if expected:
        assert decision.reason is ParticipationReason.CONTINUATION
