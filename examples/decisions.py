"""Replay two Nexus policies with synthetic data. No network, model, storage or chat client."""

from datetime import UTC, datetime, timedelta

from nexus.modules.conversation.domain.episode import (
    Episode,
    EpisodeCategory,
    EpisodeVisibility,
    disclosure,
    retention,
)
from nexus.modules.conversation.domain.turn_plan import TurnCandidate, plan_turn


def main() -> None:
    now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    # Candidate metadata is enough. The planner never needs to parse message bodies.
    pending = [
        TurnCandidate(
            message_id=mid,
            sender_id=sender,
            occurred_at=now - timedelta(seconds=age),
            directed=directed,
        )
        for mid, sender, age, directed in (
            ("m1", "Bo", 110, False),
            ("m2", "Lin", 12, True),
            ("m3", "Lin", 9, False),
            ("m4", "Bo", 2, False),
        )
    ]
    plan = plan_turn(pending, at=now)
    print(f"Target: {plan.target_message_id} ({plan.reason.value})")
    print("One turn:", ", ".join(plan.include_ids))
    print("Superseded:", ", ".join(plan.supersede_ids))

    # This episode comes from an earlier private conversation, not the group above.
    event = Episode(
        episode_id="e1",
        tenant_id="demo",
        channel_type="wechat",
        channel_instance_id="demo-device",
        subject_identity_id="person-lin",
        subject_channel_user_id="Lin",
        conversation_id="dm-lin",
        source_message_id="note-1",
        context_message_id=None,
        category=EpisodeCategory.LEISURE,
        quote="今晚去看电影，先保密。",
        context_quote="",
        event_date=now.date(),
        occurred_at=now,
        last_confirmed_at=now,
        confirmations=1,
        visibility=EpisodeVisibility.PRIVATE,
    )
    print()
    for who, chat, direct, days in (
        ("Lin", "dm-lin", True, 0),
        ("Lin", "group", False, 0),
        ("Bo", "dm-bo", True, 0),
        ("Lin", "dm-lin", True, 15),
    ):
        at = now + timedelta(days=days)
        allowed = disclosure(event, requester=who, direct=direct, conversation_id=chat, now=at)
        score = retention(event, now=at)
        verdict = "ALLOW" if allowed else "BLOCK"
        print(f"Day {days:2}  {who:3}  {chat:6}  retention={score:.5f}  {verdict}")


if __name__ == "__main__":
    main()
