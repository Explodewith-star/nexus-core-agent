"""偏好应用层的测试：打分、命中注入、以及"长出新爱好"的四道闸门。

这里用**手写替身**而不是 ``cast``：``PreferenceService`` 会真的读
``uow.preferences``，用 ``cast(ConversationUnitOfWork, fake)`` 会在运行时
``AttributeError``——那正是项目里反复踩过的那个坑。

G1（拒绝自我繁殖）是整套机制的命门，所以它在这里有多条独立的测试：
任何人都可能在某次改动里不小心让它失效，而失效的症状要几周后才看得出来
（她开始只聊那几件事），那时已经很难追到是哪次改动引入的。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest
from social_fake import FakeSocial

from nexus.modules.conversation.application.ports import PreferenceMatcher
from nexus.modules.conversation.application.preference import (
    PreferenceConfig,
    PreferenceService,
)
from nexus.modules.conversation.domain.preference import (
    LearnedPreference,
    Preference,
    PreferenceKind,
    PreferenceState,
    candidate_in_source,
)
from nexus.shared.infra.clock import SystemClock

NOW = datetime(2026, 11, 10, 4, 0, tzinfo=UTC)
AGENT = "wxid_agent"

HOTPOT = Preference(
    pref_id="hotpot",
    kind=PreferenceKind.LIKE,
    strength=0.9,
    topics=("火锅",),
    statement="你爱吃火锅",
    behaviour="眼睛一亮，追问锅底",
    boundary="别把话题硬拽回火锅",
    state=PreferenceState.LIKE,
)


def learned(
    topic: str,
    *,
    endorsers: tuple[str, ...],
    state: str = "like",
    source_message_ids: tuple[str, ...] = (),
) -> LearnedPreference:
    return LearnedPreference(
        pref_id=topic,
        topic=topic,
        state=PreferenceState(state),
        strength=0.55,
        endorsers=endorsers,
        source_message_ids=source_message_ids,
    )


@dataclass
class FakePreferenceRepo:
    rows: list[Any] = field(default_factory=list)
    active_calls: int = 0
    require_sources_calls: list[bool] = field(default_factory=list)
    recorded: list[tuple[str, str, str]] = field(default_factory=list)
    recorded_sources: list[str | None] = field(default_factory=list)
    promoted: list[tuple[str, str, float]] = field(default_factory=list)
    #: ``{topic_key: (endorsers, seen_count)}``——模拟已有候选
    pending: dict[str, tuple[tuple[str, ...], int]] = field(default_factory=dict)

    async def active(
        self,
        agent_id: str,
        *,
        require_sources: bool = False,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> list[Any]:
        self.active_calls += 1
        self.require_sources_calls.append(require_sources)
        return [row for row in self.rows if not require_sources or row.source_message_ids]

    async def candidates(
        self,
        agent_id: str,
        *,
        since: datetime,
        require_sources: bool = False,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> list[tuple[str, tuple[str, ...], int]]:
        return [(key, *value) for key, value in self.pending.items()]

    async def record_candidate(
        self,
        *,
        agent_id: str,
        topic_key: str,
        topic: str,
        endorser: str,
        occurred_at: datetime,
        source_message_id: str | None = None,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> None:
        self.recorded.append((topic_key, topic, endorser))
        self.recorded_sources.append(source_message_id)
        endorsers, seen = self.pending.get(topic_key, ((), 0))
        merged = (*endorsers, endorser) if endorser not in endorsers else endorsers
        self.pending[topic_key] = (merged, seen + 1)

    async def promote(self, *, agent_id: str, topic_key: str, state: str, strength: float) -> None:
        self.promoted.append((topic_key, state, strength))


@dataclass
class FakeUow:
    preferences: FakePreferenceRepo
    social: FakeSocial = field(default_factory=FakeSocial)
    committed: int = 0

    async def commit(self) -> None:
        self.committed += 1


@dataclass
class FakeMatcher:
    results: tuple[dict[str, float], ...]
    calls: list[tuple[tuple[str | None, ...], dict[str, tuple[str, ...]]]] = field(
        default_factory=list
    )

    async def score_groups(
        self, *, text: str | None, groups: Mapping[str, Sequence[str]]
    ) -> dict[str, float]:
        return (await self.score_groups_batch(texts=(text,), groups=groups))[0]

    async def score_groups_batch(
        self,
        *,
        texts: Sequence[str | None],
        groups: Mapping[str, Sequence[str]],
    ) -> tuple[dict[str, float], ...]:
        self.calls.append((tuple(texts), {key: tuple(value) for key, value in groups.items()}))
        return self.results


def build(
    *,
    config: PreferenceConfig | None = None,
    rows: list[Any] | None = None,
    matcher: PreferenceMatcher | None = None,
) -> tuple[PreferenceService, FakeUow]:
    repo = FakePreferenceRepo(rows=rows or [])
    uow = FakeUow(preferences=repo)

    class _Factory:
        def __call__(self) -> Any:
            return _Ctx(uow)

    return (
        PreferenceService(_Factory(), (HOTPOT,), matcher, SystemClock(), config),
        uow,
    )


class _Ctx:
    def __init__(self, uow: FakeUow) -> None:
        self._uow = uow

    async def __aenter__(self) -> FakeUow:
        return self._uow

    async def __aexit__(self, *exc: object) -> None:
        return None


# ---------------------------------------------------------------- 真语料核对


class TestCandidateInSource:
    """候选必须真的出现在对方原话里——挡掉"她自己说的话被回填成爱好"。"""

    def test_present_is_accepted(self) -> None:
        assert candidate_in_source("火锅", "晚上去吃火锅吗")

    def test_absent_is_rejected(self) -> None:
        assert not candidate_in_source("露营", "晚上去吃火锅吗")

    def test_punctuation_and_case_are_ignored(self) -> None:
        assert candidate_in_source("螺蛳粉", "我想吃螺蛳粉！！")

    def test_empty_candidate_is_rejected(self) -> None:
        assert not candidate_in_source("  ", "随便聊聊")


# ------------------------------------------------------------------- G1/G2


class TestObserve:
    async def test_agent_itself_never_endorses(self) -> None:
        """**命门**：她自己在对话里提到火锅不能算"别人推荐"。"""
        service, uow = build()

        await service.observe(
            agent_id=AGENT,
            candidate="火锅",
            endorser=AGENT,
            now=NOW,
            source_text="我也爱吃火锅",
            feeling="pleased",
        )

        assert uow.preferences.recorded == []

    async def test_neutral_feeling_does_not_teach(self) -> None:
        """没被打动的那一轮不学——否则三周后她喜欢上所有聊过的东西。"""
        service, uow = build()

        await service.observe(
            agent_id=AGENT,
            candidate="火锅",
            endorser="u1",
            now=NOW,
            source_text="晚上去吃火锅",
            feeling="neutral",
        )

        assert uow.preferences.recorded == []

    async def test_negative_feeling_does_not_teach(self) -> None:
        service, uow = build()

        await service.observe(
            agent_id=AGENT,
            candidate="火锅",
            endorser="u1",
            now=NOW,
            source_text="晚上去吃火锅",
            feeling="annoyed",
        )

        assert uow.preferences.recorded == []

    async def test_ungrounded_candidate_is_rejected(self) -> None:
        """模型把**自己回复里**的词填进 noticed 时，这一句就挡住了。"""
        service, uow = build()

        await service.observe(
            agent_id=AGENT,
            candidate="露营",
            endorser="u1",
            now=NOW,
            source_text="晚上去吃火锅",
            feeling="pleased",
        )

        assert uow.preferences.recorded == []

    async def test_grounded_and_pleased_records_candidate(self) -> None:
        service, uow = build()

        await service.observe(
            agent_id=AGENT,
            candidate="火锅",
            endorser="u1",
            now=NOW,
            source_text="晚上去吃火锅吗",
            feeling="warmed",
        )

        assert uow.preferences.recorded == [("火锅", "火锅", "u1")]

    async def test_candidate_tracks_only_original_messages_that_support_the_topic(self) -> None:
        service, uow = build(config=PreferenceConfig(allow_untracked_learned=False))

        await service.observe(
            agent_id=AGENT,
            candidate="火锅",
            endorser="u1",
            now=NOW,
            source_text="今晚想吃火锅",
            source_messages=(("source-a", "今晚想吃火锅"), ("source-b", "那就周末见")),
            feeling="pleased",
        )

        assert uow.preferences.recorded_sources == ["source-a"]

    async def test_single_endorser_only_reaches_curious(self) -> None:
        """一个人推荐不转正（G2）——那可能只是他自己的爱好。

        但也不该什么都不记：``curious`` 是"好像还行？"这一档，既符合人，
        也给了撤回的空间。
        """
        service, uow = build()

        await service.observe(
            agent_id=AGENT,
            candidate="火锅",
            endorser="u1",
            now=NOW,
            source_text="晚上去吃火锅吗",
            feeling="pleased",
        )

        assert [item[1] for item in uow.preferences.promoted] == ["curious"]

    async def test_two_distinct_endorsers_promote(self) -> None:
        service, uow = build()
        uow.preferences.pending["火锅"] = (("u1",), 1)

        await service.observe(
            agent_id=AGENT,
            candidate="火锅",
            endorser="u2",
            now=NOW,
            source_text="我也想吃火锅",
            feeling="pleased",
        )

        assert uow.preferences.promoted
        topic_key, state, strength = uow.preferences.promoted[0]
        assert topic_key == "火锅"
        assert state == "like"
        # 长出来的永远低于种子（0.9）：数据不该盖过设定。
        assert strength < 0.9

    async def test_learning_disabled_does_nothing(self) -> None:
        service, uow = build(config=PreferenceConfig(learn_enabled=False))

        await service.observe(
            agent_id=AGENT,
            candidate="火锅",
            endorser="u1",
            now=NOW,
            source_text="晚上去吃火锅吗",
            feeling="pleased",
        )

        assert uow.preferences.recorded == []


# ------------------------------------------------------------------- 加载


class TestLoad:
    async def test_learned_rows_merge_with_seeds(self) -> None:
        service, _ = build(rows=[learned("露营", endorsers=("u1", "u2"))])

        snapshot = await service.load(agent_id=AGENT, text=None)

        assert {item.pref_id for item in snapshot.seeds} == {"hotpot"}
        assert {item.pref_id for item in snapshot.learned} == {"露营"}

    async def test_untracked_learned_rows_are_omitted_when_provenance_is_required(self) -> None:
        service, uow = build(
            rows=[learned("露营", endorsers=("u1", "u2"))],
            config=PreferenceConfig(allow_untracked_learned=False),
        )

        snapshot = await service.load(agent_id=AGENT, text=None)

        assert snapshot.learned == ()
        assert {item.pref_id for item in snapshot.seeds} == {"hotpot"}
        assert uow.preferences.active_calls == 1
        assert uow.preferences.require_sources_calls == [True]

    async def test_tracked_learned_rows_expose_source_message_ids(self) -> None:
        service, uow = build(
            rows=[
                learned(
                    "露营",
                    endorsers=("u1", "u2"),
                    source_message_ids=("source-a", "source-b"),
                )
            ],
            config=PreferenceConfig(allow_untracked_learned=False),
        )

        snapshot = await service.load(agent_id=AGENT, text=None)

        assert snapshot.source_message_ids == ("source-a", "source-b")
        assert uow.preferences.require_sources_calls == [True]

    async def test_seed_wins_over_same_id(self) -> None:
        """文件是人改过的东西，不该被数据覆盖。"""
        service, _ = build(rows=[learned("火锅", endorsers=("u1", "u2"))])

        snapshot = await service.load(agent_id=AGENT, text=None)

        assert snapshot.learned == ()

    async def test_batch_load_scores_messages_individually_and_keeps_strongest_hit(self) -> None:
        matcher = FakeMatcher(results=({"hotpot": 0.53}, {"hotpot": 0.78}))
        service, uow = build(matcher=matcher)
        texts = ("今晚吃点清淡的", "天气冷想吃火锅")

        snapshot = await service.load_batch(agent_id=AGENT, texts=texts)

        assert matcher.calls == [(texts, {"hotpot": ("火锅",)})]
        assert uow.preferences.active_calls == 1
        assert snapshot.hit is not None
        assert snapshot.hit.score == 0.78

    async def test_archived_rows_are_not_loaded(self) -> None:
        service, _ = build(rows=[learned("露营", endorsers=("u1", "u2"), state="archived")])

        snapshot = await service.load(agent_id=AGENT, text=None)

        assert snapshot.learned == ()


# ------------------------------------------------------------------- 静态段


async def test_static_never_contains_learned_preferences() -> None:
    """长出来的偏好**不能**进稳定前缀：它会变，变一次就破一次缓存。"""
    service, _ = build(rows=[learned("露营", endorsers=("u1", "u2"))])

    snapshot = await service.load(agent_id=AGENT, text=None)

    assert "火锅" in snapshot.render_static()
    assert "露营" not in snapshot.render_static()


@pytest.mark.parametrize("text", ["", None])
async def test_empty_text_produces_no_hit(text: str | None) -> None:
    service, _ = build()

    snapshot = await service.load(agent_id=AGENT, text=text)

    assert snapshot.hit is None
