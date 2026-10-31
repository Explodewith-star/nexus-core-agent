"""心智状态的落库验收（真库）。

单测证明了状态演化是纯函数，这里证明**它真的落得下去、读得回来**。
这几张表有一个只有真库才会暴露的坑：所有范围校验都是 Python 侧 + DB CHECK
双写的，写错一个方向时单测全绿、真库直接 500，而症状在回复里表现为
"她突然莫名亢奋或低落"，从日志里根本看不出来是脏值。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.domain.mind import (
    Mood,
    Reflection,
    ReflectionScope,
    Relationship,
)
from nexus.modules.conversation.infrastructure.repositories import (
    SqlAgentMindRepository,
    SqlAgentReflectionRepository,
    SqlAgentThoughtRepository,
)
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
AGENT = "whale-test"
USER = "wxid_test_user"


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(get_settings().database_url)
    factory = create_session_factory(engine)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
async def clean(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[None]:
    async def wipe() -> None:
        async with session_factory() as s:
            await s.execute(
                text("TRUNCATE agent_moods, relationship_states, agent_thoughts, agent_reflections")
            )
            await s.commit()

    await wipe()
    yield
    await wipe()


async def test_mood_roundtrip(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    async with session_factory() as s:
        repo = SqlAgentMindRepository(s)
        await repo.save_mood(AGENT, Mood(valence=-0.4, arousal=0.6, patience=0.3), now=NOW)
        await s.commit()

    async with session_factory() as s:
        loaded = await SqlAgentMindRepository(s).load_mood(AGENT)

    assert loaded is not None
    mood, evolved_at = loaded
    assert mood.valence == pytest.approx(-0.4)
    assert mood.patience == pytest.approx(0.3)
    assert evolved_at == NOW


async def test_mood_is_upserted_not_duplicated(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """心情是单行状态，写两次必须覆盖。写成两行会让"当前心情"取决于读取顺序。"""
    later = NOW + timedelta(hours=1)
    async with session_factory() as s:
        repo = SqlAgentMindRepository(s)
        await repo.save_mood(AGENT, Mood(valence=0.5), now=NOW)
        await repo.save_mood(AGENT, Mood(valence=-0.5), now=later)
        await s.commit()

    async with session_factory() as s:
        loaded = await SqlAgentMindRepository(s).load_mood(AGENT)
        count = (await s.execute(text("SELECT count(*) FROM agent_moods"))).scalar_one()

    assert count == 1
    assert loaded is not None
    assert loaded[0].valence == pytest.approx(-0.5)
    assert loaded[1] == later


async def test_mood_missing_returns_none(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    async with session_factory() as s:
        assert await SqlAgentMindRepository(s).load_mood(AGENT) is None


async def test_mood_check_constraint_rejects_out_of_range(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """DB 侧也必须挡住。绕过 Python 的写入方（手工 SQL、将来的任务）不该能写脏值。"""
    async with session_factory() as s:
        with pytest.raises(IntegrityError):
            await s.execute(
                text(
                    "INSERT INTO agent_moods (agent_id, valence, arousal, patience, updated_at) "
                    "VALUES (:a, 3.0, 0.5, 0.5, :at)"
                ),
                {"a": AGENT, "at": NOW},
            )
        await s.rollback()


async def test_relationship_roundtrip_and_upsert(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    first = Relationship(familiarity=0.2, warmth=0.1, interaction_count=1, last_interaction_at=NOW)
    second = Relationship(
        familiarity=0.3,
        warmth=-0.4,
        interaction_count=2,
        last_interaction_at=NOW + timedelta(minutes=5),
    )
    async with session_factory() as s:
        repo = SqlAgentMindRepository(s)
        await repo.save_relationship(
            agent_id=AGENT, channel_user_id=USER, relationship=first, now=NOW
        )
        await repo.save_relationship(
            agent_id=AGENT, channel_user_id=USER, relationship=second, now=NOW
        )
        await s.commit()

    async with session_factory() as s:
        loaded = await SqlAgentMindRepository(s).load_relationship(
            agent_id=AGENT, channel_user_id=USER
        )
        count = (await s.execute(text("SELECT count(*) FROM relationship_states"))).scalar_one()

    assert count == 1
    assert loaded is not None
    assert loaded.familiarity == pytest.approx(0.3)
    assert loaded.warmth == pytest.approx(-0.4)
    assert loaded.interaction_count == 2


async def test_relationship_is_per_person(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """同一个人在私聊和群里是同一个朋友：按人存，不按会话存。"""
    async with session_factory() as s:
        repo = SqlAgentMindRepository(s)
        await repo.save_relationship(
            agent_id=AGENT,
            channel_user_id="u1",
            relationship=Relationship(familiarity=0.8, interaction_count=20),
            now=NOW,
        )
        await repo.save_relationship(
            agent_id=AGENT,
            channel_user_id="u2",
            relationship=Relationship(familiarity=0.1, interaction_count=1),
            now=NOW,
        )
        await s.commit()

    async with session_factory() as s:
        repo = SqlAgentMindRepository(s)
        first = await repo.load_relationship(agent_id=AGENT, channel_user_id="u1")
        second = await repo.load_relationship(agent_id=AGENT, channel_user_id="u2")

    assert first is not None and second is not None
    assert first.familiarity == pytest.approx(0.8)
    assert second.familiarity == pytest.approx(0.1)


async def test_thought_is_persisted(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    async with session_factory() as s:
        await SqlAgentThoughtRepository(s).record(
            tenant_id="t1",
            conversation_id="conv-1",
            message_id="m1",
            thought="又来这套",
            appraisal="annoyed",
            occurred_at=NOW,
        )
        await s.commit()

    async with session_factory() as s:
        row = (
            await s.execute(
                text(
                    "SELECT thought, appraisal, message_id FROM agent_thoughts "
                    "WHERE conversation_id = 'conv-1'"
                )
            )
        ).one()

    assert row[0] == "又来这套"
    assert row[1] == "annoyed"
    assert row[2] == "m1"


async def test_reflection_roundtrip_and_ordering(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    async with session_factory() as s:
        repo = SqlAgentReflectionRepository(s)
        for index in range(3):
            await repo.add(
                Reflection(
                    insight=f"看法{index}",
                    confidence=0.5,
                    created_at=NOW + timedelta(hours=index),
                ),
                agent_id=AGENT,
                subject_id=USER,
                conversation_id="conv-1",
            )
        await s.commit()

    async with session_factory() as s:
        repo = SqlAgentReflectionRepository(s)
        recent = await repo.recent(agent_id=AGENT, subject_id=USER, limit=2)
        last = await repo.last_created_at(agent_id=AGENT, subject_id=USER)
        since = await repo.count_since(agent_id=AGENT, since=NOW + timedelta(hours=1))

    # 最新的在前：注入 prompt 时"最近怎么想"比"最早怎么想"重要
    assert [item.insight for item in recent] == ["看法2", "看法1"]
    assert all(item.scope is ReflectionScope.PERSON for item in recent)
    assert last == NOW + timedelta(hours=2)
    assert since == 2


async def test_reflection_is_scoped_per_person(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """对 A 的琢磨绝不能进 B 的 prompt——那是张冠李戴。"""
    async with session_factory() as s:
        repo = SqlAgentReflectionRepository(s)
        await repo.add(
            Reflection(insight="他最近压力大", confidence=0.5, created_at=NOW),
            agent_id=AGENT,
            subject_id="u1",
            conversation_id="conv-1",
        )
        await s.commit()

    async with session_factory() as s:
        repo = SqlAgentReflectionRepository(s)
        other = await repo.recent(agent_id=AGENT, subject_id="u2", limit=5)

    assert other == []
