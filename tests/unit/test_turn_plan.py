"""会话级合并规划（L3 影子模式的纯函数部分）。

这里守的是"切真跑之后不会静默丢消息"：任何一条没被并进批的候选，
必须出现在 ``supersede_ids`` 里——那是"看过了、这次不单独回"的唯一凭证。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nexus.modules.conversation.domain.turn_plan import (
    TurnCandidate,
    TurnPlanReason,
    plan_turn,
)
from nexus.shared.domain.errors import InvalidValueError

NOW = datetime(2026, 11, 20, 9, 40, tzinfo=UTC)


def cand(
    message_id: str,
    *,
    sender: str = "u1",
    seconds_ago: int = 0,
    directed: bool = False,
) -> TurnCandidate:
    return TurnCandidate(
        message_id=message_id,
        sender_id=sender,
        occurred_at=NOW - timedelta(seconds=seconds_ago),
        directed=directed,
    )


def test_empty_candidates_produce_an_empty_plan() -> None:
    plan = plan_turn((), at=NOW)

    assert plan.reason is TurnPlanReason.EMPTY
    assert plan.target_message_id is None
    assert plan.include_ids == () and plan.supersede_ids == ()


def test_fresh_directed_wins_even_when_newer_chatter_exists() -> None:
    """ "我问了她要回"不能因为后面来了十句闲聊就饿死。"""
    plan = plan_turn(
        (
            cand("q", seconds_ago=60, directed=True),
            cand("a", sender="u2", seconds_ago=40),
            cand("b", sender="u3", seconds_ago=20),
            cand("c", sender="u2", seconds_ago=5),
        ),
        at=NOW,
    )

    assert plan.reason is TurnPlanReason.DIRECTED
    assert plan.target_message_id == "q"
    assert plan.include_ids == ("q",)
    assert set(plan.supersede_ids) == {"a", "b", "c"}


def test_oldest_fresh_directed_is_chosen_not_the_newest() -> None:
    """先问的问题先答；两条提问都在窗口内时取更早的那条。"""
    plan = plan_turn(
        (
            cand("q1", sender="u1", seconds_ago=120, directed=True),
            cand("q2", sender="u2", seconds_ago=30, directed=True),
        ),
        at=NOW,
    )

    assert plan.target_message_id == "q1"
    assert plan.supersede_ids == ("q2",)


def test_directed_outside_the_window_no_longer_wins() -> None:
    """超过三分钟的 @ 不再算"还在等她回答"——话题已经翻篇了。"""
    plan = plan_turn(
        (
            cand("old-q", seconds_ago=300, directed=True),
            cand("chat", sender="u2", seconds_ago=10),
        ),
        at=NOW,
    )

    assert plan.reason is TurnPlanReason.LATEST
    assert plan.target_message_id == "chat"
    assert plan.supersede_ids == ("old-q",)


def test_no_directed_takes_latest_and_supersedes_the_rest() -> None:
    """没人点她：只接最新那段（conflation），更早的逐条留痕。"""
    plan = plan_turn(
        (
            cand("m1", seconds_ago=50),
            cand("m2", sender="u2", seconds_ago=30),
            cand("m3", seconds_ago=10),
        ),
        at=NOW,
    )

    assert plan.reason is TurnPlanReason.LATEST
    assert plan.target_message_id == "m3"
    assert plan.include_ids == ("m3",)
    assert plan.supersede_ids == ("m1", "m2")


def test_all_stale_speaks_not_at_all_but_still_leaves_a_mark() -> None:
    """全部过期就不开口——但"决定不接"必须和"没看见"分得开。"""
    plan = plan_turn(
        (
            cand("m1", seconds_ago=600),
            cand("m2", seconds_ago=200),
        ),
        at=NOW,
    )

    assert plan.reason is TurnPlanReason.ALL_STALE
    assert plan.target_message_id is None
    assert plan.supersede_ids == ("m1", "m2")


def test_same_sender_burst_after_the_target_joins_the_batch() -> None:
    plan = plan_turn(
        (
            cand("q", seconds_ago=60, directed=True),
            cand("q2", seconds_ago=50),
            cand("q3", seconds_ago=40),
            cand("other", sender="u2", seconds_ago=30),
        ),
        at=NOW,
    )

    assert plan.include_ids == ("q", "q2", "q3")
    assert plan.supersede_ids == ("other",)


def test_batch_is_capped_and_the_overflow_is_superseded_not_dropped() -> None:
    plan = plan_turn(
        (
            cand("q", seconds_ago=90, directed=True),
            cand("q2", seconds_ago=80),
            cand("q3", seconds_ago=70),
            cand("q4", seconds_ago=60),
        ),
        at=NOW,
        max_batch=2,
    )

    assert plan.include_ids == ("q", "q2")
    assert plan.supersede_ids == ("q3", "q4")


def test_plan_is_order_independent() -> None:
    """仓储可能给出任意顺序；规划必须按 (occurred_at, seq, id) 自己排。"""
    items = [
        cand("b", sender="u2", seconds_ago=30),
        cand("a", sender="u1", seconds_ago=60, directed=True),
        cand("c", sender="u3", seconds_ago=10),
    ]

    assert plan_turn(tuple(items), at=NOW) == plan_turn(tuple(reversed(items)), at=NOW)


def test_include_and_supersede_never_overlap() -> None:
    plan = plan_turn(
        tuple(cand(f"m{i}", seconds_ago=100 - i * 10) for i in range(10)),
        at=NOW,
        max_batch=3,
    )

    assert not set(plan.include_ids) & set(plan.supersede_ids)
    assert len(plan.include_ids) + len(plan.supersede_ids) == 10


@pytest.mark.parametrize("max_batch", [0, -1])
def test_max_batch_must_be_positive(max_batch: int) -> None:
    with pytest.raises(InvalidValueError):
        plan_turn((cand("m1"),), at=NOW, max_batch=max_batch)
