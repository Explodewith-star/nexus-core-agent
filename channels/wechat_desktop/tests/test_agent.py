from __future__ import annotations

from typing import Any

from nexus_channel_wechat.agent import ChannelAgent
from nexus_channel_wechat.messages import RawMessage


class FakeSource:
    def __init__(self, batches: list[list[RawMessage]]) -> None:
        self._batches = list(batches)
        self.polls = 0

    def describe(self) -> str:
        return "fake"

    def poll(self) -> list[RawMessage]:
        index = min(self.polls, len(self._batches) - 1)
        self.polls += 1
        return self._batches[index]


class RecordingSink:
    def __init__(self, *, accept: bool = True) -> None:
        self.events: list[dict[str, Any]] = []
        self._accept = accept

    def emit(self, event: dict[str, Any]) -> bool:
        self.events.append(event)
        return self._accept


def raw(local_id: int) -> RawMessage:
    return RawMessage(
        chat_id="c1",
        chat_name="群",
        is_group=True,
        sender_id="u1",
        sender_name="小明",
        local_id=local_id,
        create_time=1793332800 + local_id,
        text=f"消息 {local_id}",
    )


def build(batches: list[list[RawMessage]], sink: RecordingSink) -> ChannelAgent:
    return ChannelAgent(
        source=FakeSource(batches),
        mapper=lambda message: {"event_id": f"c1:{message.local_id}", "seq": message.local_id},
        sink=sink,
        poll_interval_seconds=0.01,
    )


def test_run_once_emits_every_message() -> None:
    sink = RecordingSink()
    agent = build([[raw(1), raw(2), raw(3)]], sink)

    accepted = agent.run_once()

    assert accepted == 3
    assert [event["seq"] for event in sink.events] == [1, 2, 3]


def test_empty_poll_emits_nothing() -> None:
    sink = RecordingSink()
    agent = build([[]], sink)

    assert agent.run_once() == 0
    assert sink.events == []


def test_rejected_events_are_not_counted() -> None:
    sink = RecordingSink(accept=False)
    agent = build([[raw(1), raw(2)]], sink)

    assert agent.run_once() == 0
    assert len(sink.events) == 2
    assert agent.emitted == 0


def test_counters_accumulate_across_runs() -> None:
    sink = RecordingSink()
    agent = build([[raw(1)], [raw(2), raw(3)]], sink)

    assert agent.run_once() == 1
    assert agent.run_once() == 2
    assert agent.polls == 2
    assert agent.emitted == 3
