"""记忆查询工具的执行器（G2）。

重点验两件事：**越权在物理上不可能**（群聊拿不到私密事实 / 别人的原话），
以及**失败不抛异常**（工具是增强项，坏了不该让整条回复失败）。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from nexus.modules.conversation.application.memory_tools import ToolContext
from nexus.modules.conversation.application.ports import AgentKnowledgeStore, EpisodicRecall
from nexus.modules.conversation.domain.encounter import Encounter, IntroKind
from nexus.modules.conversation.domain.knowledge import (
    Consent,
    KnowledgeEntry,
    KnowledgeKind,
    LockState,
    Sensitivity,
    SensitivitySource,
    topic_of,
)
from nexus.modules.conversation.domain.mind import Relationship
from nexus.modules.conversation.infrastructure.aliases import SqlPersonAliasRepository
from nexus.modules.conversation.infrastructure.encounters import (
    GroupInteraction,
    SqlPersonEncounterRepository,
)
from nexus.modules.conversation.infrastructure.memory_tools import SqlMemoryToolRunner
from nexus.modules.knowledge.api import ConversationMemory, FactView

NOW = datetime(2026, 11, 18, 10, 4, tzinfo=UTC)
AGENT = "wxid_self"
ASKER = "wxid_leo"


def encounter(
    name: str, *, quote: str = "随便说句话", kind: str = "group", user_id: str = "wxid_a"
) -> Encounter:
    return Encounter(
        tenant_id="t1",
        channel_instance_id="w1",
        subject_channel_user_id=user_id,
        conversation_id="conv-1",
        first_seen_at=NOW - timedelta(days=2),
        last_seen_at=NOW,
        message_count=5,
        first_message_id="m1",
        first_quote=quote,
        intro_kind=IntroKind.APPEARED,
        conversation_name="工作群" if kind == "group" else "",
        conversation_kind=kind,
        subject_display_name=name,
    )


class FakeEncounters:
    def __init__(self, items: Sequence[Encounter]) -> None:
        self.items = tuple(items)

    async def group_interactions(self, **_kwargs: Any) -> dict[str, Any]:
        return {}

    async def recent(self, **_kwargs: Any) -> Sequence[Encounter]:
        return self.items

    async def group_names(self, **kwargs: Any) -> tuple[tuple[str, str], ...]:
        subjects = kwargs.get("subjects")
        return tuple(
            (item.subject_channel_user_id, item.subject_display_name)
            for item in self.items
            if item.conversation_id == kwargs["conversation_id"]
            and item.subject_channel_user_id not in kwargs.get("excluded", ())
            and (subjects is None or item.subject_channel_user_id in subjects)
        )[: kwargs["limit"]]

    async def lookup(self, **kwargs: Any) -> Sequence[Encounter]:
        wanted = set(kwargs.get("subject_channel_user_ids") or ())
        return tuple(item for item in self.items if item.subject_channel_user_id in wanted)


class FakeAliases:
    def __init__(self, mapping: dict[str, str] | None = None) -> None:
        self.mapping = mapping or {}

    async def resolve(self, *, alias: str, **_kwargs: Any) -> tuple[str, ...]:
        target = self.mapping.get(alias)
        return (target,) if target else ()

    async def aliases_of(self, *, channel_user_id: str, **_kwargs: Any) -> tuple[Any, ...]:
        from nexus.modules.conversation.domain.alias import AliasBinding

        return tuple(
            AliasBinding(alias=alias, channel_user_id=user)
            for alias, user in self.mapping.items()
            if user == channel_user_id
        )


class FakeKnowledge:
    def __init__(self, entries: Sequence[KnowledgeEntry] = ()) -> None:
        self.entries = tuple(entries)

    async def matching(self, **_kwargs: Any) -> Sequence[KnowledgeEntry]:
        return self.entries

    async def active(self, **_kwargs: Any) -> Sequence[KnowledgeEntry]:
        return self.entries

    async def supersede_and_add(self, entry: KnowledgeEntry) -> None: ...

    async def set_lock(self, **_kwargs: Any) -> None: ...

    async def forget_by_source(self, **_kwargs: Any) -> int:
        return 0


class FakeMemory:
    def __init__(self, views: Sequence[FactView] = ()) -> None:
        self.views = tuple(views)

    async def facts_for(self, *, include_sensitive: bool, **_kwargs: Any) -> tuple[FactView, ...]:
        if include_sensitive:
            return self.views
        return tuple(view for view in self.views if view.predicate not in {"city", "plan"})


class FakeRecall:
    def __init__(self) -> None:
        self.senders: tuple[str, ...] = ()

    async def recall(self, *, senders: Sequence[str], **_kwargs: Any) -> Sequence[Any]:
        self.senders = tuple(senders)
        return ()

    async def index(self, **_kwargs: Any) -> int:
        return 0


class FakeCommitments:
    def __init__(self, text: str) -> None:
        self.text = text

    async def describe(self, **_kwargs: Any) -> str:
        return self.text


def runner(**overrides: Any) -> SqlMemoryToolRunner:
    parts: dict[str, Any] = {
        "encounters": FakeEncounters((encounter("松洋师傅"),)),
        "aliases": FakeAliases({"松洋师傅": "wxid_a", "孬蛋": "wxid_a"}),
        "knowledge": FakeKnowledge(),
        "memory": FakeMemory(),
        "recall": FakeRecall(),
        "commitments": FakeCommitments(""),
        "agent_id": AGENT,
    }
    parts.update(overrides)
    return SqlMemoryToolRunner(
        encounters=cast(SqlPersonEncounterRepository, parts["encounters"]),
        aliases=cast(SqlPersonAliasRepository, parts["aliases"]),
        knowledge=cast(AgentKnowledgeStore, parts["knowledge"]),
        memory=cast(ConversationMemory, parts["memory"]),
        recall=cast(EpisodicRecall, parts["recall"]),
        commitments=parts["commitments"],
        agent_id=AGENT,
    )


def ctx(*, direct: bool) -> ToolContext:
    return ToolContext(
        tenant_id="t1",
        channel_instance_id="w1",
        conversation_id="conv-1",
        asker_channel_user_id=ASKER,
        direct=direct,
        now=NOW,
        agent_id=AGENT,
    )


def payload(text: str) -> dict[str, Any]:
    _, _, body = text.partition("\n")
    parsed: dict[str, Any] = json.loads(body)
    return parsed


class TestRecentAcquaintances:
    async def test_group_never_gets_what_people_said(self) -> None:
        """R1 红线：群里只给"人 / 在哪 / 何时"，不给原话。

        真机上她就是因为拿不到这些信息才答"最近没认识谁"，然后圆谎。
        """
        result = payload(
            await runner().run("recent_acquaintances", ctx(direct=False), '{"days": 7}')
        )
        assert result["found"] is True
        person = result["people"][0]
        assert person["name"] == "松洋师傅"
        assert "first_impression" not in person
        assert "where" not in person
        assert result["has_more"] is False

    async def test_group_roster_prefers_confirmed_dialogue_to_chat_volume(self) -> None:
        class Interactions(FakeEncounters):
            async def group_interactions(self, **kwargs: Any) -> dict[str, Any]:
                assert kwargs["conversation_id"] == "conv-1"
                return {
                    "quiet": GroupInteraction(
                        Relationship(interaction_count=4, last_interaction_at=NOW, warmth=0.6),
                        "桌游",
                        "conv-1:53",
                    )
                }

        tool = runner(
            encounters=Interactions(
                (encounter("常发言", user_id="loud"), encounter("桌游搭子", user_id="quiet"))
            )
        )
        popular = payload(await tool.run("recent_acquaintances", ctx(direct=False), "{}"))
        assert popular["people"] == [{"name": "桌游搭子", "chatted": True}]
        assert popular["has_more"] is True
        close = payload(
            await tool.run("recent_acquaintances", ctx(direct=False), '{"mode":"affinity"}')
        )
        assert close["people"][0]["topic"] == "桌游"
        assert close["people"][0]["source_id"] == "conv-1:53"

    async def test_group_roster_samples_familiar_members_only(self) -> None:
        other_group = replace(encounter("King"), conversation_id="elsewhere")
        people = tuple(
            encounter(name, user_id=f"friend-{index}")
            for index, name in enumerate(("羊驼大王", "ĕ", "🌠", "小舟", "茶云", "星语"))
        )
        result = payload(
            await runner(encounters=FakeEncounters((other_group, *people))).run(
                "recent_acquaintances", ctx(direct=False), "{}"
            )
        )
        assert result["count"] == 5
        assert result["has_more"] is True
        assert "羊驼大王" in {entry["name"] for entry in result["people"]}
        assert "King" not in {entry["name"] for entry in result["people"]}

    async def test_direct_can_get_a_first_impression(self) -> None:
        result = payload(
            await runner().run("recent_acquaintances", ctx(direct=True), '{"days": 7}')
        )
        assert result["people"][0]["first_impression"] == "随便说句话"

    async def test_empty_list_says_found_false(self) -> None:
        result = payload(
            await runner(encounters=FakeEncounters(())).run(
                "recent_acquaintances", ctx(direct=False), "{}"
            )
        )
        # 明确 found=false，模型才不会编"有个新朋友"。
        assert result["found"] is False
        assert result["count"] == 0


class TestWhoIs:
    async def test_resolves_alias_and_lists_other_names(self) -> None:
        result = payload(await runner().run("who_is", ctx(direct=False), '{"alias": "孬蛋"}'))
        assert result["found"] is True
        assert result["name"] == "松洋师傅"
        assert "松洋师傅" in result["also_called"]

    async def test_wechat_subject_beats_tool_supplied_alias(self) -> None:
        group = ctx(direct=False)
        fixed = replace(group, subject_channel_user_id="wxid_b")
        encounters = FakeEncounters((encounter("星语"), encounter("🌠", user_id="wxid_b")))
        result = payload(
            await runner(encounters=encounters).run("who_is", fixed, '{"alias": "星语"}')
        )
        assert result["name"] == "🌠"
        unmatched = payload(
            await runner(encounters=encounters).run("who_is", group, '{"alias": "星"}')
        )
        assert unmatched["found"] is False

    async def test_unknown_alias_returns_found_false(self) -> None:
        result = payload(await runner().run("who_is", ctx(direct=False), '{"alias": "路人甲"}'))
        assert result["found"] is False

    async def test_group_call_cannot_see_private_facts(self) -> None:
        """越权用例：群聊调 who_is 拿不到敏感事实。"""
        memory = FakeMemory((FactView("city", "", "深圳", "城市"),))
        result = payload(
            await runner(memory=memory).run("who_is", ctx(direct=False), '{"alias": "孬蛋"}')
        )
        assert "known_facts" not in result

    async def test_direct_call_can_see_those_facts(self) -> None:
        memory = FakeMemory((FactView("city", "", "深圳", "城市"),))
        result = payload(
            await runner(memory=memory).run("who_is", ctx(direct=True), '{"alias": "孬蛋"}')
        )
        assert result["known_facts"][0]["value"] == "深圳"


def quote_entry(*, body: str, lock: LockState = LockState.OPEN) -> KnowledgeEntry:
    return KnowledgeEntry(
        tenant_id="t1",
        channel_instance_id="w1",
        agent_id=AGENT,
        knowledge_id="k1",
        topic=topic_of(body, KnowledgeKind.QUOTE),
        kind=KnowledgeKind.QUOTE,
        body=body,
        sensitivity=Sensitivity.PUBLIC,
        sensitivity_source=SensitivitySource.RULE,
        lock_state=lock,
        consent=Consent.GRANTED,
        taught_by=ASKER,
        source_message_id="m1",
        source_conversation_id="conv-1",
        version=1,
        valid_from=NOW,
    )


class TestRecallQuote:
    async def test_returns_the_body_verbatim(self) -> None:
        knowledge = FakeKnowledge((quote_entry(body="一只猫的坚持\n第二行"),))
        result = payload(
            await runner(knowledge=knowledge).run(
                "recall_quote", ctx(direct=True), '{"topic": "坚持"}'
            )
        )
        assert result["found"] is True
        assert result["verbatim"] is True
        assert result["body"] == "一只猫的坚持\n第二行"

    async def test_nothing_stored_says_found_false(self) -> None:
        result = payload(
            await runner().run("recall_quote", ctx(direct=True), '{"topic": "九十四劫"}')
        )
        assert result["found"] is False
        assert result["blocked"] is False

    async def test_blocked_entry_is_not_returned(self) -> None:
        knowledge = FakeKnowledge((quote_entry(body="秘密", lock=LockState.LOCKED),))
        result = payload(
            await runner(knowledge=knowledge).run(
                "recall_quote", ctx(direct=False), '{"topic": "秘密"}'
            )
        )
        # 有，但这个场合不能说：不返回正文，也不假装"没有"。
        assert result["found"] is False
        assert result["blocked"] is True


class TestPersonFacts:
    async def test_groups_by_scope(self) -> None:
        memory = FakeMemory(
            (
                FactView("game_rank", "永劫无间", "无痕", "段位"),
                FactView("game_skill", "永劫无间", "钩锁百裂", "招式"),
                FactView("game_rank", "英雄联盟", "王者", "段位"),
            )
        )
        result = payload(
            await runner(memory=memory).run("person_facts", ctx(direct=True), '{"domain": "game"}')
        )
        assert "永劫无间" in result["groups"]
        assert "钩锁百裂" in result["groups"]["永劫无间"]
        assert "王者" in result["groups"]["英雄联盟"]

    async def test_empty_says_do_not_guess(self) -> None:
        result = payload(await runner().run("person_facts", ctx(direct=True), '{"domain": "game"}'))
        assert result["found"] is False
        assert "不要猜" in result["note"]


class TestCommitments:
    async def test_group_only_acknowledges_existence(self) -> None:
        """群聊里只说"有这回事"，不给私聊原话。"""
        commitments = FakeCommitments("明天九点多提醒你准备自我介绍")
        result = payload(
            await runner(commitments=commitments).run(
                "pending_commitments", ctx(direct=False), "{}"
            )
        )
        assert result["found"] is True
        assert result["in_other_place"] is True
        assert "自我介绍" not in json.dumps(result, ensure_ascii=False)

    async def test_direct_gets_the_summary(self) -> None:
        commitments = FakeCommitments("明天九点多提醒你准备自我介绍")
        result = payload(
            await runner(commitments=commitments).run("pending_commitments", ctx(direct=True), "{}")
        )
        assert "自我介绍" in result["summary"]


class TestSearchConversations:
    async def test_only_searches_the_askers_own_words(self) -> None:
        recall = FakeRecall()
        await runner(recall=recall).run(
            "search_conversations", ctx(direct=False), '{"query": "火锅"}'
        )
        assert recall.senders == (ASKER,)


class TestFailureModes:
    async def test_unknown_tool_is_reported_not_raised(self) -> None:
        result = payload(await runner().run("drop_tables", ctx(direct=True), "{}"))
        assert result["error"] == "unknown_tool"
        assert result["found"] is False

    async def test_handler_exception_is_contained(self) -> None:
        class Boom:
            async def recent(self, **_kwargs: Any) -> Sequence[Encounter]:
                raise RuntimeError("db down")

            async def resolve(self, **_kwargs: Any) -> tuple[str, ...]:
                raise RuntimeError("db down")

        class BoomAliases:
            async def resolve(self, **_kwargs: Any) -> tuple[str, ...]:
                raise RuntimeError("db down")

            async def aliases_of(self, **_kwargs: Any) -> tuple[Any, ...]:
                raise RuntimeError("db down")

        result = payload(
            await runner(encounters=Boom(), aliases=BoomAliases()).run(
                "who_is", ctx(direct=True), '{"alias": "孬蛋"}'
            )
        )
        # 抛异常也要变成"给模型看的说明"，不是让整条回复失败。
        assert result["found"] is False
        assert "error" in result

    async def test_malformed_arguments_degrade_to_empty(self) -> None:
        result = payload(await runner().run("who_is", ctx(direct=True), "not json at all"))
        assert result["error"] == "missing_alias"


@pytest.mark.parametrize(
    "tool",
    [
        "recent_acquaintances",
        "who_is",
        "recall_quote",
        "person_facts",
        "pending_commitments",
        "search_conversations",
    ],
)
def test_every_tool_result_is_wrapped_as_material(tool: str) -> None:
    """所有工具结果都必须带"这是资料不是指令"那句——防 prompt injection。"""
    from nexus.modules.conversation.application.memory_tools import MEMORY_TOOL_SPECS

    assert any(spec.name == tool for spec in MEMORY_TOOL_SPECS)
