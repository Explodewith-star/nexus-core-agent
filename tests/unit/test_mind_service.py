"""心智状态应用层的测试：加载、演化、渲染、反思闸门。

这里用**手写替身**而不是 ``cast``：``MindService`` 会真的读三个仓储，
用 ``cast(ConversationUnitOfWork, fake)`` 会在运行到 ``uow.mind`` 时才
``AttributeError``——那正是项目里反复踩过的那个坑。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from social_fake import FakeSocial

from nexus.modules.conversation.application.mind import (
    MindConfig,
    MindService,
    ReflectionWriter,
)
from nexus.modules.conversation.application.ports import HistoryMessage, MoodState
from nexus.modules.conversation.domain.mind import (
    Appraisal,
    Mood,
    Reflection,
    ReflectionScope,
    Relationship,
    TimeBand,
)
from nexus.shared.application.llm import LlmRequest, LlmResponse, LlmUsage
from nexus.shared.application.result import Ok

NOW = datetime(2026, 11, 2, 4, 0, tzinfo=UTC)  # 本地 12:00（下午）


def message(index: int, text: str = "好累啊") -> HistoryMessage:
    return HistoryMessage(
        message_id=f"m{index}",
        sender_channel_user_id="u1",
        occurred_at=NOW - timedelta(minutes=index),
        content={"parts": [{"type": "text", "text": text}]},
    )


@dataclass
class FakeMindRepo:
    mood: MoodState | None = None
    relationship: Relationship | None = None
    saved_moods: list[Mood] = field(default_factory=list)
    saved_relationships: list[Relationship] = field(default_factory=list)

    async def load_mood(self, agent_id: str) -> MoodState | None:
        return self.mood

    async def save_mood(self, agent_id: str, state: MoodState, *, now: datetime) -> None:
        self.saved_moods.append(state.mood)
        self.mood = state

    async def load_relationship(self, *, agent_id: str, channel_user_id: str) -> Any:
        return self.relationship

    async def save_relationship(
        self, *, agent_id: str, channel_user_id: str, relationship: Relationship, now: datetime
    ) -> None:
        self.saved_relationships.append(relationship)
        self.relationship = relationship


@dataclass
class FakeThoughts:
    rows: list[dict[str, Any]] = field(default_factory=list)

    async def record(self, **kwargs: Any) -> None:
        self.rows.append(kwargs)


@dataclass
class FakeReflections:
    rows: list[Reflection] = field(default_factory=list)
    count_queries: list[datetime] = field(default_factory=list)

    async def recent(
        self,
        *,
        agent_id: str,
        subject_id: str,
        limit: int,
        require_sources: bool = False,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> list[Reflection]:
        return self.rows[:limit]

    async def add(
        self, reflection: Reflection, *, agent_id: str, subject_id: str, conversation_id: str | None
    ) -> None:
        self.rows.append(reflection)

    async def count_since(self, *, agent_id: str, since: datetime) -> int:
        self.count_queries.append(since)
        return sum(1 for row in self.rows if row.created_at >= since)

    async def last_created_at(self, *, agent_id: str, subject_id: str) -> datetime | None:
        return self.rows[-1].created_at if self.rows else None


@dataclass
class FakeUow:
    social: FakeSocial = field(default_factory=FakeSocial)
    mind: FakeMindRepo = field(default_factory=FakeMindRepo)
    thoughts: FakeThoughts = field(default_factory=FakeThoughts)
    reflections: FakeReflections = field(default_factory=FakeReflections)


class FakeLlm:
    def __init__(self, payload: str = '{"insights": []}') -> None:
        self.payload = payload
        self.calls: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.calls.append(request)
        return LlmResponse(
            text=self.payload, model="fake", usage=LlmUsage(), latency_ms=1, finish_reason="stop"
        )


class FakeClock:
    def now(self) -> datetime:
        return NOW


def uow() -> Any:
    return FakeUow()


# --------------------------------------------------------------------- 加载


@pytest.mark.parametrize("offset", [UTC, timezone(timedelta(hours=8))])
async def test_real_midnight_renders_deep_night_for_both_clock_representations(offset: Any) -> None:
    now = datetime.fromisoformat("2026-11-02T00:02:00+08:00").astimezone(offset)
    snapshot = await MindService().load(FakeUow(), channel_user_id="u1", now=now)
    assert snapshot.band is TimeBand.LATE_NIGHT
    assert "现在是深夜" in snapshot.render()
    assert "现在是早上" not in snapshot.render()


async def test_load_without_state_returns_baseline() -> None:
    service = MindService(MindConfig(agent_id="whale"))
    snapshot = await service.load(uow(), channel_user_id="u1", now=NOW)

    assert snapshot.mood == Mood.baseline(TimeBand.AFTERNOON)
    assert snapshot.relationship is None
    assert snapshot.reflections == ()


async def test_load_settles_mood_toward_baseline() -> None:
    # valence 半衰期 2 小时：过 2 小时正好回到一半
    repo = FakeMindRepo(
        mood=MoodState(
            mood=Mood(valence=-0.8, arousal=0.6, patience=0.2),
            evolved_at=NOW - timedelta(hours=2),
        )
    )
    service = MindService(MindConfig(agent_id="whale"))
    snapshot = await service.load(FakeUow(mind=repo), channel_user_id="u1", now=NOW)

    assert snapshot.mood.valence == pytest.approx(-0.4, abs=0.02)
    assert snapshot.mood.patience > 0.2


async def test_load_does_not_write_anything() -> None:
    """读路径不落库：否则"她刷新了一下状态"也会消耗一次写入。"""
    repo = FakeMindRepo()
    await MindService().load(FakeUow(mind=repo), channel_user_id="u1", now=NOW)

    assert repo.saved_moods == []
    assert repo.saved_relationships == []


async def test_load_reports_silence_from_last_interaction() -> None:
    repo = FakeMindRepo(
        relationship=Relationship(
            familiarity=0.4,
            warmth=0.2,
            interaction_count=5,
            last_interaction_at=NOW - timedelta(hours=8),
        )
    )
    snapshot = await MindService().load(FakeUow(mind=repo), channel_user_id="u1", now=NOW)

    assert snapshot.silence == timedelta(hours=8)


async def test_disabled_service_injects_nothing() -> None:
    repo = FakeMindRepo(mood=MoodState(mood=Mood(valence=0.9), evolved_at=NOW))
    service = MindService(MindConfig(enabled=False))

    snapshot = await service.load(FakeUow(mind=repo), channel_user_id="u1", now=NOW)
    await service.observe(
        FakeUow(mind=repo), channel_user_id="u1", appraisal=Appraisal.HURT, now=NOW
    )

    assert snapshot.relationship is None
    assert repo.saved_moods == []


# --------------------------------------------------------------------- 渲染


async def test_render_is_human_language() -> None:
    snapshot = await MindService().load(uow(), channel_user_id=None, now=NOW)
    text = snapshot.render()

    assert "下午" in text
    assert "0." not in text
    assert "=" not in text


async def test_render_marks_reflections_as_guesses() -> None:
    """少了"这是你的猜测"这句，模型会把编的东西当事实引用。"""
    repo = FakeReflections(
        rows=[Reflection(insight="他最近工作压力挺大", confidence=0.5, created_at=NOW)]
    )
    snapshot = await MindService().load(FakeUow(reflections=repo), channel_user_id="u1", now=NOW)

    assert "猜测" in snapshot.render()
    assert "他最近工作压力挺大" in snapshot.render()


async def test_render_of_late_night_says_so() -> None:
    late = datetime(2026, 11, 2, 17, 0, tzinfo=UTC)  # 本地 01:00
    snapshot = await MindService().load(uow(), channel_user_id=None, now=late)

    assert "深夜" in snapshot.render()


# --------------------------------------------------------------------- 演化


async def test_observe_applies_feeling_to_mood_only() -> None:
    """心情在这里推进；**关系不在这里**。

    关系的唯一事实源是 ``social_relationships``（带渠道维度，实测 197 次互动
    在推进）。``MindService`` 曾经也写一张 ``relationship_states``，但回复路径
    总是带 social 上下文，那个分支从不触发（该表 0 行）——两张表各存一套就是
    "关系"分叉。2026-11-25 删掉了写入，这条测试守住"别再写回去"。
    """
    repo = FakeMindRepo()
    service = MindService(MindConfig(agent_id="whale"))
    fake = FakeUow(mind=repo)

    await service.observe(fake, channel_user_id="u1", appraisal=Appraisal.HURT, now=NOW)

    assert repo.saved_moods[0].valence < 0
    assert repo.saved_relationships == [], "关系推进在 social_relationships，不在这里"


async def test_observe_without_speaking_leaves_relationship_alone() -> None:
    """群里绝大多数消息她都不说话。把"看见"也算互动，一周内每个群友都"很熟"。"""
    repo = FakeMindRepo()
    await MindService().observe(
        FakeUow(mind=repo),
        channel_user_id="u1",
        appraisal=Appraisal.ANNOYED,
        now=NOW,
        spoke=False,
    )

    assert len(repo.saved_moods) == 1
    assert repo.saved_relationships == []


async def test_observe_without_user_skips_relationship() -> None:
    repo = FakeMindRepo()
    await MindService().observe(
        FakeUow(mind=repo), channel_user_id=None, appraisal=Appraisal.PLEASED, now=NOW
    )

    assert len(repo.saved_moods) == 1
    assert repo.saved_relationships == []


async def test_observe_uses_snapshot_mood_not_baseline() -> None:
    """必须接着**这一轮开始时**的状态往下走，否则一轮之内加载到的历史全丢。"""
    repo = FakeMindRepo()
    service = MindService()
    fake = FakeUow(mind=repo)
    snapshot = await service.load(fake, channel_user_id="u1", now=NOW)

    await service.observe(
        fake, channel_user_id="u1", appraisal=Appraisal.HURT, now=NOW, snapshot=snapshot
    )

    saved = repo.saved_moods[0]
    # hurt 的目标点是 (-0.70, 0.60, 基线-0.55)，alpha 0.45 → 走 45%
    assert saved.valence == pytest.approx(-0.315, abs=0.001)
    assert saved.arousal == pytest.approx(0.4625, abs=0.001)
    assert saved.patience == pytest.approx(0.4525, abs=0.001)


# --------------------------------------------------------------------- 反思


async def test_reflection_skipped_without_enough_messages() -> None:
    llm = FakeLlm()
    writer = ReflectionWriter(llm, FakeClock(), agent_id="whale")

    result = await writer.maybe_reflect(
        FakeUow(),
        conversation_id="c1",
        channel_user_id="u1",
        recent=[],
        transcript="你好\n嗨",
        now=NOW,
    )

    assert isinstance(result, Ok)
    assert result.value == 0
    assert llm.calls == []


async def test_reflection_runs_when_due() -> None:
    llm = FakeLlm('{"insights": ["他最近工作压力挺大", "聊到游戏会明显话多"]}')
    writer = ReflectionWriter(llm, FakeClock(), agent_id="whale")
    recent = [message(i) for i in range(20)]
    fake = FakeUow()

    result = await writer.maybe_reflect(
        fake,
        conversation_id="c1",
        channel_user_id="u1",
        recent=recent,
        transcript="我最近工作好累\n早点睡",
        now=NOW,
    )

    assert isinstance(result, Ok)
    assert result.value == 2
    assert [row.insight for row in fake.reflections.rows] == [
        "他最近工作压力挺大",
        "聊到游戏会明显话多",
    ]
    assert fake.reflections.rows[0].scope is ReflectionScope.PERSON


async def test_reflection_filters_self_revealing_insights() -> None:
    llm = FakeLlm('{"insights": ["作为一个AI，我注意到用户总是很累", "他不太喜欢被叫全名"]}')
    writer = ReflectionWriter(llm, FakeClock(), agent_id="whale")
    recent = [message(i) for i in range(20)]
    fake = FakeUow()

    await writer.maybe_reflect(
        fake,
        conversation_id="c1",
        channel_user_id="u1",
        recent=recent,
        transcript="累死了",
        now=NOW,
    )

    assert [row.insight for row in fake.reflections.rows] == ["他不太喜欢被叫全名"]


async def test_reflection_respects_daily_cap() -> None:
    llm = FakeLlm('{"insights": ["又一条"]}')
    writer = ReflectionWriter(llm, FakeClock(), agent_id="whale")
    recent = [message(i) for i in range(20)]
    fake = FakeUow()
    fake.reflections.rows = [
        Reflection(insight=f"旧{i}", confidence=0.5, created_at=NOW - timedelta(hours=1))
        for i in range(3)
    ]

    result = await writer.maybe_reflect(
        fake, conversation_id="c1", channel_user_id="u1", recent=recent, transcript="x", now=NOW
    )

    assert isinstance(result, Ok)
    assert result.value == 0
    assert llm.calls == []


@pytest.mark.parametrize("offset", [UTC, timezone(timedelta(hours=8))])
async def test_reflection_daily_query_uses_actual_local_midnight(offset: Any) -> None:
    now = datetime.fromisoformat("2026-11-02T00:02:00+08:00").astimezone(offset)
    fake = FakeUow()
    writer = ReflectionWriter(FakeLlm(), FakeClock(), agent_id="whale")
    await writer.maybe_reflect(
        fake,
        conversation_id="c1",
        channel_user_id="u1",
        recent=[],
        transcript="合成对话",
        now=now,
    )
    assert fake.reflections.count_queries == [datetime.fromisoformat("2026-11-01T16:00:00+00:00")]


async def test_reflection_without_user_does_nothing() -> None:
    llm = FakeLlm()
    writer = ReflectionWriter(llm, FakeClock(), agent_id="whale")

    result = await writer.maybe_reflect(
        FakeUow(), conversation_id="c1", channel_user_id=None, recent=[], transcript="x", now=NOW
    )

    assert isinstance(result, Ok)
    assert result.value == 0


async def test_reflection_survives_garbage_output() -> None:
    llm = FakeLlm("这不是 JSON")
    writer = ReflectionWriter(llm, FakeClock(), agent_id="whale")
    recent = [message(i) for i in range(20)]
    fake = FakeUow()

    result = await writer.maybe_reflect(
        fake, conversation_id="c1", channel_user_id="u1", recent=recent, transcript="x", now=NOW
    )

    assert isinstance(result, Ok)
    assert result.value == 0
    assert fake.reflections.rows == []


@pytest.mark.parametrize("appraisal", list(Appraisal))
async def test_every_appraisal_keeps_state_in_range(appraisal: Appraisal) -> None:
    repo = FakeMindRepo(
        mood=MoodState(mood=Mood(valence=1.0, arousal=1.0, patience=0.0), evolved_at=NOW)
    )
    service = MindService()
    fake = FakeUow(mind=repo)

    await service.observe(fake, channel_user_id="u1", appraisal=appraisal, now=NOW)

    mood = repo.saved_moods[0]
    assert -1.0 <= mood.valence <= 1.0
    assert 0.0 <= mood.arousal <= 1.0
    assert 0.0 <= mood.patience <= 1.0
