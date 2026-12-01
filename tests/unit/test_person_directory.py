"""「这个人是谁」的唯一入口。

这一组守的是**一致性**而不是某个函数的行为：`who_is` / 熟人册 / 补画像 /
证据池以前各自查表，任何一处漏改就是"认人忽好忽坏"。所以断言都写成
"同一个问题经由目录得到的答案与零件一致"。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from nexus.modules.conversation.application.encounters import (
    EncounterTracker,
    render_encounters,
    render_roster,
)
from nexus.modules.conversation.application.person_directory import (
    LocalPersonDirectory,
    PersonContext,
)
from nexus.modules.conversation.domain.alias import AliasBinding
from nexus.modules.conversation.domain.encounter import Encounter, IntroKind

NOW = datetime(2026, 11, 25, 10, tzinfo=UTC)


def encounter(
    user_id: str = "wxid_tea",
    *,
    name: str = "茶云",
    where: str = "西安桌游gogo",
    last_seen: datetime | None = None,
) -> Encounter:
    return Encounter(
        tenant_id="t1",
        channel_instance_id="wx-1",
        subject_channel_user_id=user_id,
        conversation_id=f"chat-{user_id}",
        first_seen_at=NOW - timedelta(days=8),
        last_seen_at=last_seen or NOW,
        message_count=12,
        first_message_id=f"{user_id}:1",
        first_quote="我是茶云",
        intro_kind=IntroKind.SELF_INTRO,
        conversation_name=where,
        conversation_kind="group",
        subject_display_name=name,
    )


class FakeAliases:
    def __init__(self, mapping: dict[str, str] | None = None) -> None:
        self.mapping = mapping or {}

    async def resolve(self, *, alias: str, **_: Any) -> tuple[str, ...]:
        target = self.mapping.get(alias)
        return (target,) if target else ()

    async def aliases_of(self, *, channel_user_id: str, **_: Any) -> tuple[AliasBinding, ...]:
        return tuple(
            AliasBinding(alias=alias, channel_user_id=user)
            for alias, user in self.mapping.items()
            if user == channel_user_id
        )


class FakeEncounters:
    def __init__(self, items: Sequence[Encounter]) -> None:
        self.items = tuple(items)
        self.recent_kwargs: list[dict[str, Any]] = []

    async def recent(self, **kwargs: Any) -> Sequence[Encounter]:
        self.recent_kwargs.append(kwargs)
        return tuple(self.items)[: kwargs.get("limit", 8)]

    async def resolve(self, *, channel_user_ids: Sequence[str], **_: Any) -> Sequence[Encounter]:
        return tuple(
            item for item in self.items if item.subject_channel_user_id in channel_user_ids
        )

    async def lookup(
        self, *, subject_channel_user_ids: Sequence[str], **_: Any
    ) -> Sequence[Encounter]:
        wanted = set(subject_channel_user_ids)
        return tuple(item for item in self.items if item.subject_channel_user_id in wanted)


class FakeNamedPeople:
    def __init__(self, named: Sequence[tuple[str, str]] = ()) -> None:
        self.named = tuple(named)
        self.calls: list[dict[str, Any]] = []

    async def people_named_in(self, **kwargs: Any) -> Sequence[tuple[str, str]]:
        self.calls.append(kwargs)
        return self.named


class FakeMemory:
    def __init__(self) -> None:
        self.described: list[str] = []
        self.evidenced: list[str] = []

    async def describe(self, *, channel_user_id: str, **_: Any) -> str:
        self.described.append(channel_user_id)
        return f"{channel_user_id} 喜欢打王者"

    async def evidence(self, *, channel_user_id: str, **_: Any) -> Sequence[tuple[str, str]]:
        self.evidenced.append(channel_user_id)
        return ((f"fact:{channel_user_id}", f"{channel_user_id} 喜欢打王者"),)


def directory(
    *,
    encounters: Sequence[Encounter] | None = None,
    aliases: dict[str, str] | None = None,
    named: Sequence[tuple[str, str]] = (),
    memory: FakeMemory | None = None,
) -> LocalPersonDirectory:
    return LocalPersonDirectory(
        aliases=FakeAliases(aliases),  # type: ignore[arg-type]
        encounters=FakeEncounters(encounters if encounters is not None else [encounter()]),
        named_people=FakeNamedPeople(named),
        memory=memory,  # type: ignore[arg-type]
    )


async def test_by_alias_resolves_through_the_alias_store_without_fetching_facts() -> None:
    """``who_is`` 只要"是谁"：结构化事实由它自己渲染，不该多查一次画像。"""
    memory = FakeMemory()
    person = await directory(aliases={"茶云": "wxid_tea"}, memory=memory).by_alias(
        tenant_id="t1",
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        alias="茶云",
        at=NOW,
    )

    assert person is not None
    assert person.channel_user_id == "wxid_tea"
    assert person.name == "茶云"
    assert person.aliases == ("茶云",)
    assert person.where == "西安桌游gogo"
    assert person.facts == ""
    assert memory.described == []


async def test_by_alias_falls_back_to_display_name_when_alias_is_unknown() -> None:
    """真人很少严格按别名说话：别名查不到时按显示名包含匹配。"""
    person = await directory(encounters=[encounter(name="茶云萝莉")]).by_alias(
        tenant_id="t1",
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        alias="茶云萝",
        at=NOW,
    )

    assert person is not None
    assert person.channel_user_id == "wxid_tea"


async def test_by_alias_returns_none_instead_of_inventing_someone() -> None:
    person = await directory().by_alias(
        tenant_id="t1",
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        alias="查无此人",
        at=NOW,
    )

    assert person is None


async def test_by_alias_marks_ambiguity_without_picking_a_person() -> None:
    """同名的人不止一个时必须能被上层看出来（该追问而不是随便挑）。"""
    older = replace(encounter("wxid_old", name="洋哥"), last_seen_at=NOW - timedelta(days=1))
    newer = encounter("wxid_new", name="洋哥")
    # 别名查不到时走"显示名包含"兜底，这时才可能出现多个候选人。
    person = await directory(encounters=[older, newer]).by_alias(
        tenant_id="t1",
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        alias="洋哥",
        at=NOW,
    )

    assert person is not None
    assert person.channel_user_id == ""
    assert person.display_name == ""
    assert person.ambiguous is True


async def test_named_in_carries_facts_so_the_profile_block_can_be_built() -> None:
    memory = FakeMemory()
    people = await directory(
        encounters=[encounter("wxid_alpaca", name="羊驼大王")],
        named=[("羊驼", "wxid_alpaca")],
        memory=memory,
    ).named_in(
        tenant_id="t1",
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        conversation_id="chat",
        text="羊驼是谁",
        at=NOW,
    )

    assert [item.channel_user_id for item in people] == ["wxid_alpaca"]
    assert people[0].facts
    assert memory.described == ["wxid_alpaca"]
    assert memory.evidenced == [], "补画像不该顺手把证据也取了（证据池会再取一次）"


async def test_named_in_gives_identity_only_when_there_is_no_encounter() -> None:
    """有称呼但没接触记录：只给身份，不编"在哪认识的"。"""
    people = await directory(encounters=[], named=[("路人", "wxid_x")]).named_in(
        tenant_id="t1",
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        conversation_id="chat",
        text="路人是谁",
        at=NOW,
    )

    assert len(people) == 1
    assert people[0].channel_user_id == "wxid_x"
    assert people[0].where == ""


async def test_facts_of_returns_evidence_pairs_for_the_verifier() -> None:
    memory = FakeMemory()
    person = await directory(memory=memory).facts_of(
        tenant_id="t1",
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        channel_user_id="wxid_tea",
        at=NOW,
    )

    assert person.facts
    assert person.fact_items == (("fact:wxid_tea", "wxid_tea 喜欢打王者"),)
    assert memory.evidenced == ["wxid_tea"]


async def test_recent_passes_dedupe_window_and_carries_aliases() -> None:
    encounters = FakeEncounters([encounter()])
    people = await LocalPersonDirectory(
        aliases=FakeAliases({"茶云": "wxid_tea"}),  # type: ignore[arg-type]
        encounters=encounters,
    ).recent(
        tenant_id="t1",
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        at=NOW,
        days=30,
        limit=15,
        exclude_user_ids=("wxid_self",),
    )

    assert encounters.recent_kwargs[-1]["limit"] == 15
    assert encounters.recent_kwargs[-1]["days"] == 30
    assert people[0].aliases == ("茶云",)


def test_render_encounters_is_the_same_renderer_as_the_roster() -> None:
    """两份渲染器必然漂：措辞决定模型会不会说"我不认识他"，只能有一份。"""
    item = encounter()
    plain = render_encounters([item])
    assert "（也叫" not in plain
    with_alias = render_encounters([item], aliases={"wxid_tea": ("少萝",)})
    assert "茶云（也叫 少萝）" in with_alias
    assert with_alias == render_roster(
        [
            PersonContext(
                channel_user_id="wxid_tea",
                display_name="茶云",
                aliases=("少萝",),
                where=item.where(),
                conversation_kind="group",
                first_seen_at=item.first_seen_at,
                last_seen_at=item.last_seen_at,
                message_count=item.message_count,
                first_quote=item.first_quote,
                intro_kind=item.intro_kind,
            )
        ]
    )


async def test_tracker_resolve_ignores_the_recent_window() -> None:
    """``EncounterTracker.resolve`` 必须绕过"最近 N 个"窗口。

    很久没说话的人用 ``recent`` 反查不到，``who_is`` 就会答"不认识"——
    尽管库里明明有他。
    """
    store = FakeEncounters([encounter("wxid_quiet")])
    tracker = EncounterTracker(store, agent_channel_user_id="wxid_self")  # type: ignore[arg-type]

    found = await tracker.resolve(
        tenant_id="t1",
        channel_instance_id="wx-1",
        channel_user_ids=("wxid_quiet",),
    )

    assert [item.subject_channel_user_id for item in found] == ["wxid_quiet"]
    assert store.recent_kwargs == [], "不能靠 recent 兜底：它就是那个会漏人的窗口"
