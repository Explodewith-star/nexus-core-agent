"""偏好落库验收（真库）：`agent_preferences` 的写入、交叉验证与衰减。

单测证明了"算得对"，这里证明**它真的落得下去、读得回来**，而且
`uq` / `CHECK` 约束在真库上确实生效。这两件事在内存替身上永远看不出来——
P1–P4 期间踩过的 `ForeignKeyViolation` 全是这么漏掉的。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.preference import PreferenceService
from nexus.modules.conversation.domain.preference import PreferenceState
from nexus.modules.conversation.infrastructure.repositories import SqlPreferenceRepository
from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork
from nexus.shared.infra.clock import SystemClock
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
AGENT = "whale-test"
USER_A = "wxid_a"
USER_B = "wxid_b"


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
            await s.execute(text("TRUNCATE agent_preferences CASCADE"))
            await s.commit()

    await wipe()
    yield
    await wipe()


async def test_candidate_is_persisted(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    async with session_factory() as s:
        await SqlPreferenceRepository(s).record_candidate(
            agent_id=AGENT,
            topic_key="火锅",
            topic="火锅",
            endorser=USER_A,
            occurred_at=NOW,
        )
        await s.commit()

    async with session_factory() as s:
        active = await SqlPreferenceRepository(s).active(AGENT)

    assert [item.pref_id for item in active] == ["火锅"]
    assert active[0].state is PreferenceState.CURIOUS
    assert active[0].endorsers == (USER_A,)


async def test_same_person_twice_keeps_one_endorser(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """G2 的前置条件：重复推荐不能让 endorse 列表里出现同一个人两次。

    否则「一个人推荐三次」会被数成"三个人"，交叉验证直接失效。
    """
    async with session_factory() as s:
        repo = SqlPreferenceRepository(s)
        for _ in range(3):
            await repo.record_candidate(
                agent_id=AGENT,
                topic_key="露营",
                topic="露营",
                endorser=USER_A,
                occurred_at=NOW,
            )
        await s.commit()

    async with session_factory() as s:
        candidates = await SqlPreferenceRepository(s).candidates(
            AGENT, since=NOW - timedelta(days=1)
        )

    assert len(candidates) == 1
    topic_key, endorsers, seen_count = candidates[0]
    assert topic_key == "露营"
    assert endorsers == (USER_A,)
    assert seen_count == 3


async def test_promote_and_decay_roundtrip(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    async with session_factory() as s:
        repo = SqlPreferenceRepository(s)
        await repo.record_candidate(
            agent_id=AGENT,
            topic_key="露营",
            topic="露营",
            endorser=USER_A,
            occurred_at=NOW,
        )
        await repo.promote(agent_id=AGENT, topic_key="露营", state="like", strength=0.55)
        await s.commit()

    async with session_factory() as s:
        active = await SqlPreferenceRepository(s).active(AGENT)
    assert active[0].state is PreferenceState.LIKE
    assert active[0].strength == pytest.approx(0.55)

    # 一年没人提起 → 该归档。用真库验证 `decay` 的 SQL，不是验证公式。
    async with session_factory() as s:
        archived = await SqlPreferenceRepository(s).decay(
            agent_id=AGENT,
            now=NOW + timedelta(days=400),
            half_life_days=180,
            archive_days=360,
        )
        await s.commit()

    assert archived == 1
    async with session_factory() as s:
        assert await SqlPreferenceRepository(s).active(AGENT) == []


async def test_chk_rejects_out_of_range_strength(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """领域层与 DB CHECK 是双写的。写歪一个方向时单测全绿、真库 500。"""
    async with session_factory() as s:
        with pytest.raises(IntegrityError):
            await s.execute(
                text(
                    "INSERT INTO agent_preferences "
                    "(agent_id, topic_key, topic, state, strength, endorsers, seen_count, "
                    " first_seen_at, last_seen_at) VALUES "
                    "(:agent, 'hotpot', 'hotpot', 'curious', 1.5, ARRAY['wxid_a'], 1, :now, :now)"
                ),
                {"agent": AGENT, "now": NOW},
            )
            await s.commit()


async def test_service_end_to_end_through_real_uow(
    session_factory: async_sessionmaker[AsyncSession], clean: None
) -> None:
    """走完整链路：observe → 真库落库 → load 读回来 → 合并进快照。"""
    from nexus.modules.conversation.domain.preference import Preference, PreferenceKind

    seeds = (
        Preference(
            pref_id="hotpot",
            kind=PreferenceKind.LIKE,
            strength=0.9,
            topics=("火锅",),
            statement="你爱吃火锅",
            behaviour="追问锅底",
            boundary="别硬拽",
            state=PreferenceState.LIKE,
        ),
    )

    def factory() -> SqlAlchemyUnitOfWork:
        return SqlAlchemyUnitOfWork(session_factory)

    service = PreferenceService(factory, seeds, None, SystemClock())

    await service.observe(
        agent_id=AGENT,
        candidate="露营",
        endorser=USER_A,
        now=NOW,
        source_text="周末去露营吧",
        feeling="pleased",
    )
    await service.observe(
        agent_id=AGENT,
        candidate="露营",
        endorser=USER_B,
        now=NOW,
        source_text="我也想去露营",
        feeling="warmed",
    )

    snapshot = await service.load(agent_id=AGENT, text=None)

    assert {item.pref_id for item in snapshot.seeds} == {"hotpot"}
    assert {item.pref_id for item in snapshot.learned} == {"露营"}
    # 长出来的**不进稳定前缀**：它会变，变一次就破一次上下文缓存。
    assert "露营" not in snapshot.render_static()
