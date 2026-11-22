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

from nexus.modules.conversation.application.ports import MoodState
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
                text(
                    "TRUNCATE agent_moods, relationship_states, agent_thoughts, "
                    "agent_reflections, nudge_log, agent_preferences CASCADE"
                    # 必须 CASCADE：``agent_preference_sources`` / ``agent_reflection_sources``
                    # 有外键指回这两张表，不带 CASCADE 时 Postgres 直接拒绝 TRUNCATE
                    # （即使表是空的）。测试库是一次性的，级联清空是对的。
                )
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
        await repo.save_mood(
            AGENT,
            MoodState(mood=Mood(valence=-0.4, arousal=0.6, patience=0.3), evolved_at=NOW),
            now=NOW,
        )
        await s.commit()

    async with session_factory() as s:
        loaded = await SqlAgentMindRepository(s).load_mood(AGENT)

    assert loaded is not None
    assert loaded.mood.valence == pytest.approx(-0.4)
    assert loaded.mood.patience == pytest.approx(0.3)
    assert loaded.evolved_at == NOW


async def test_mood_is_upserted_not_duplicated(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """心情是单行状态，写两次必须覆盖。写成两行会让"当前心情"取决于读取顺序。"""
    later = NOW + timedelta(hours=1)
    async with session_factory() as s:
        repo = SqlAgentMindRepository(s)
        await repo.save_mood(AGENT, MoodState(mood=Mood(valence=0.5), evolved_at=NOW), now=NOW)
        await repo.save_mood(AGENT, MoodState(mood=Mood(valence=-0.5), evolved_at=later), now=later)
        await s.commit()

    async with session_factory() as s:
        loaded = await SqlAgentMindRepository(s).load_mood(AGENT)
        count = (await s.execute(text("SELECT count(*) FROM agent_moods"))).scalar_one()

    assert count == 1
    assert loaded is not None
    assert loaded.mood.valence == pytest.approx(-0.5)
    assert loaded.evolved_at == later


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

    # ``recent()`` 返回 ``Sequence``（空集是 ``()``），不是 list——写成 ``== []``
    # 会让"确实空了"这一条永远失败，且失败信息只有 ``() == []``，看不出是类型问题。
    assert not other


async def test_attitude_and_stonewall_roundtrip(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """态度与冷落截止时间必须真的落得下去、读得回来。

    这两列是第二阶段新增的：``attitude`` 决定"这一轮该多冷"，
    ``stonewalled_until`` 决定"要不要暂时不理他"。写丢了任何一个，
    表现都是"她对被冒犯毫无反应"或"她被冒犯一次就永远不理人"。
    """
    from datetime import timedelta as _td

    until = NOW + _td(minutes=30)
    relationship = Relationship(
        familiarity=0.4,
        warmth=0.2,
        attitude=-0.62,
        interaction_count=7,
        last_interaction_at=NOW,
        stonewalled_until=until,
    )
    async with session_factory() as s:
        await SqlAgentMindRepository(s).save_relationship(
            agent_id=AGENT, channel_user_id=USER, relationship=relationship, now=NOW
        )
        await s.commit()

    async with session_factory() as s:
        loaded = await SqlAgentMindRepository(s).load_relationship(
            agent_id=AGENT, channel_user_id=USER
        )

    assert loaded is not None
    assert loaded.attitude == pytest.approx(-0.62)
    assert loaded.stonewalled_until == until


async def test_hardboiled_nudge_ledger_window_and_cap(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """拍一拍额度：窗口内按人查、日额度按全体已回应计数。

    额度放内存里通道一重启就归零，同一个人能在重连后无限拍——所以这一条
    必须是真库测试，不能只靠内存替身。
    """
    from nexus.modules.conversation.infrastructure.repositories import SqlNudgeLedger

    async with session_factory() as s:
        repo = SqlNudgeLedger(s)
        await repo.record(
            agent_id=AGENT,
            channel_user_id=USER,
            conversation_id="c1",
            responded=True,
            declined=False,
            occurred_at=NOW - timedelta(minutes=1),
        )
        await repo.record(
            agent_id=AGENT,
            channel_user_id=USER,
            conversation_id="c2",
            responded=False,
            declined=False,
            occurred_at=NOW,
        )
        await repo.record(
            agent_id=AGENT,
            channel_user_id="other",
            conversation_id="c1",
            responded=True,
            declined=False,
            occurred_at=NOW,
        )
        await s.commit()

    async with session_factory() as s:
        repo = SqlNudgeLedger(s)
        mine = await repo.recent_user_nudges(
            agent_id=AGENT, channel_user_id=USER, since=NOW - timedelta(minutes=5)
        )
        total = await repo.count_unit(agent_id=AGENT, since=NOW - timedelta(minutes=5))

    # 跨会话共享：c1 与 c2 的拍都算同一个人的
    assert len(mine) == 2
    # 日额度只数"真的回应过"的
    assert total == 2
