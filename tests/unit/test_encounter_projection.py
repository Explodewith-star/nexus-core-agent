"""熟人册投影：读走投影、写走事件表。

投影的全部价值是**可重建**——名单不对只是数据问题，不是"她不认识人"。
所以这里守三件事：① 读用的实现与写用的实现可以不同；② 登记接触后要刷新
投影；③ 投影刷新失败绝不能让"登记接触"失败。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from nexus.modules.conversation.application.encounters import EncounterTracker
from nexus.modules.conversation.domain.encounter import Encounter, IntroKind

NOW = datetime(2026, 11, 25, 10, tzinfo=UTC)


def encounter(user_id: str = "wxid_tea") -> Encounter:
    return Encounter(
        tenant_id="t1",
        channel_instance_id="wx-1",
        subject_channel_user_id=user_id,
        conversation_id="chat",
        first_seen_at=NOW,
        last_seen_at=NOW,
        message_count=3,
        first_message_id=f"{user_id}:1",
        first_quote="",
        intro_kind=IntroKind.APPEARED,
        conversation_name="群",
        conversation_kind="group",
        subject_display_name="茶云",
    )


@dataclass
class FakeStore:
    """事件表：记录写入。"""

    touched: list[dict[str, Any]] = field(default_factory=list)

    async def touch(self, **kwargs: Any) -> None:
        self.touched.append(kwargs)

    async def recent(self, **_: Any) -> Sequence[Encounter]:
        return ()

    async def lookup(self, **_: Any) -> Sequence[Encounter]:
        return ()


@dataclass
class FakeReader:
    """投影：只读，被读过什么也要能看到。"""

    people: Sequence[Encounter] = ()
    recent_calls: list[dict[str, Any]] = field(default_factory=list)
    lookup_calls: list[dict[str, Any]] = field(default_factory=list)

    async def recent(self, **kwargs: Any) -> Sequence[Encounter]:
        self.recent_calls.append(kwargs)
        return self.people

    async def lookup(self, **kwargs: Any) -> Sequence[Encounter]:
        self.lookup_calls.append(kwargs)
        return self.people


@dataclass
class FakeProjection:
    fail: bool = False
    refreshed: list[str] = field(default_factory=list)

    async def refresh(self, *, subject_channel_user_id: str, **_: Any) -> None:
        if self.fail:
            raise RuntimeError("projection down")
        self.refreshed.append(subject_channel_user_id)


def message(user_id: str = "wxid_tea") -> Any:
    return type(
        "Pending",
        (),
        {
            "tenant_id": "t1",
            "channel_instance_id": "wx-1",
            "sender_channel_user_id": user_id,
            "conversation_id": "chat",
            "message_id": f"{user_id}:9",
            "occurred_at": NOW,
            "content": {"parts": [{"type": "text", "text": "我是茶云"}]},
        },
    )()


async def test_reads_use_the_projection_while_writes_go_to_the_event_table() -> None:
    store, reader = FakeStore(), FakeReader(people=(encounter(),))
    tracker = EncounterTracker(
        store, agent_channel_user_id="wxid_self", reader=reader, projection=FakeProjection()
    )

    people = await tracker.recent(
        tenant_id="t1", channel_instance_id="wx-1", now=NOW, days=30, limit=15
    )
    found = await tracker.resolve(
        tenant_id="t1", channel_instance_id="wx-1", channel_user_ids=("wxid_tea",)
    )

    assert people == (encounter(),)
    assert found == (encounter(),)
    assert reader.recent_calls and reader.lookup_calls
    assert store.touched == [], "读不该碰事件表"


async def test_writing_refreshes_the_projection_for_that_person() -> None:
    store, projection = FakeStore(), FakeProjection()
    tracker = EncounterTracker(
        store, agent_channel_user_id="wxid_self", reader=FakeReader(), projection=projection
    )

    await tracker.observe(message())

    assert [item["subject_channel_user_id"] for item in store.touched] == ["wxid_tea"]
    assert projection.refreshed == ["wxid_tea"]


async def test_projection_failure_never_blocks_the_encounter() -> None:
    """投影只是聚合，坏了可以 --rebuild；丢接触记录不可接受。"""
    store = FakeStore()
    tracker = EncounterTracker(
        store,
        agent_channel_user_id="wxid_self",
        reader=FakeReader(),
        projection=FakeProjection(fail=True),
    )

    await tracker.observe(message())

    assert [item["subject_channel_user_id"] for item in store.touched] == ["wxid_tea"]


async def test_without_a_reader_reads_fall_back_to_the_event_table() -> None:
    """灰度/回滚路径：不注入投影时行为与引入投影前一致。"""

    @dataclass
    class StoreWithReads(FakeStore):
        people: Sequence[Encounter] = ()

        async def recent(self, **_: Any) -> Sequence[Encounter]:
            return self.people

    store = StoreWithReads(people=(encounter(),))
    tracker = EncounterTracker(store, agent_channel_user_id="wxid_self")

    people = await tracker.recent(
        tenant_id="t1", channel_instance_id="wx-1", now=NOW, days=30, limit=15
    )

    assert people == (encounter(),)
