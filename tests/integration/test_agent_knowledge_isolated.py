"""``agent_knowledge`` 的真实 Postgres 行为（自带容器，绝不碰生产库）。

为什么这条必须用真库：supersede 依赖**部分唯一索引 + DEFERRABLE 自引用外键 + 事务顺序**
三件事同时成立。内存替身对这三点一无所知——`fact_records` 的两个外键顺序坑就是这么漏过去的。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.core.container import DockerContainer
from testcontainers.core.waiting_utils import wait_for_logs

from nexus.modules.conversation.domain.knowledge import (
    Consent,
    KnowledgeEntry,
    KnowledgeKind,
    LockState,
    Sensitivity,
    SensitivitySource,
    topic_of,
)
from nexus.modules.conversation.infrastructure.knowledge import SqlAgentKnowledgeRepository
from nexus.shared.infra.db import Base

NOW = datetime(2026, 11, 17, 11, 1, tzinfo=UTC)


@pytest.fixture(scope="module")
def knowledge_database_url() -> Iterator[str]:
    container = (
        DockerContainer("pgvector/pgvector:pg17")
        .with_env("POSTGRES_USER", "knowledge_test")
        .with_env("POSTGRES_PASSWORD", "isolated_test_only")
        .with_env("POSTGRES_DB", "knowledge_test")
        .with_exposed_ports(5432)
    )
    with container:
        wait_for_logs(container, "database system is ready to accept connections", timeout=60)
        host = container.get_container_host_ip()
        port = container.get_exposed_port(5432)
        yield f"postgresql+asyncpg://knowledge_test:isolated_test_only@{host}:{port}/knowledge_test"


@pytest.fixture
async def factory(knowledge_database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    schema = f"knowledge_test_{uuid.uuid4().hex}"
    admin = create_async_engine(knowledge_database_url)
    async with admin.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        knowledge_database_url, connect_args={"server_settings": {"search_path": schema}}
    )
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda sync: Base.metadata.create_all(
                    sync, tables=[Base.metadata.tables["agent_knowledge"]]
                )
            )
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


def make_entry(
    *,
    body: str,
    kind: KnowledgeKind = KnowledgeKind.QUOTE,
    version: int = 1,
    valid_from: datetime = NOW,
    knowledge_id: str | None = None,
    lock_state: LockState = LockState.OPEN,
    consent: Consent = Consent.GRANTED,
    sensitivity: Sensitivity = Sensitivity.PUBLIC,
    source_message_id: str = "m1",
) -> KnowledgeEntry:
    return KnowledgeEntry(
        tenant_id="t1",
        channel_instance_id="w1",
        agent_id="agent",
        knowledge_id=knowledge_id or str(uuid.uuid4()),
        topic=topic_of(body, kind),
        kind=kind,
        body=body,
        sensitivity=sensitivity,
        sensitivity_source=SensitivitySource.RULE,
        lock_state=lock_state,
        consent=consent,
        taught_by="wxid_owner",
        source_message_id=source_message_id,
        source_conversation_id="conv-dm",
        version=version,
        valid_from=valid_from,
    )


async def active_rows(
    factory: async_sessionmaker[AsyncSession],
) -> list[dict[str, object]]:
    async with factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT knowledge_id, topic, body, version, valid_from, valid_to, "
                    "superseded_by_id, lock_state, consent FROM agent_knowledge "
                    "ORDER BY valid_from"
                )
            )
        ).mappings()
        return [dict(row) for row in rows]


async def test_teach_then_read_back(factory: async_sessionmaker[AsyncSession]) -> None:
    repo = SqlAgentKnowledgeRepository(factory)
    await repo.supersede_and_add(make_entry(body="床前明月光"))

    found = await repo.active(tenant_id="t1", channel_instance_id="w1", agent_id="agent")
    assert [row.body for row in found] == ["床前明月光"]
    assert found[0].kind is KnowledgeKind.QUOTE


async def test_reteaching_supersedes_in_one_transaction(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    repo = SqlAgentKnowledgeRepository(factory)
    first = make_entry(body="九十四劫")
    await repo.supersede_and_add(first)
    second = make_entry(body="九十四劫", version=2, valid_from=NOW + timedelta(seconds=1))
    await repo.supersede_and_add(second)

    rows = await active_rows(factory)
    assert len(rows) == 2, "旧版本必须留成历史行，而不是被删掉"
    old = next(row for row in rows if row["knowledge_id"] == first.knowledge_id)
    assert old["valid_to"] == NOW + timedelta(seconds=1)
    assert old["superseded_by_id"] == second.knowledge_id

    active = await repo.active(tenant_id="t1", channel_instance_id="w1", agent_id="agent")
    assert [row.body for row in active] == ["九十四劫"]
    assert active[0].version == 2


async def test_same_second_reteaching_does_not_lose_the_update(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    # 微信 create_time 只到秒，同一秒改口很常见。若不把 valid_to 推后 1 秒，
    # `ck_knowledge_valid_interval` 会拒绝整条更新，用户看到的是"教了没生效"。
    repo = SqlAgentKnowledgeRepository(factory)
    await repo.supersede_and_add(make_entry(body="九十九次劫"))
    await repo.supersede_and_add(make_entry(body="九十九次劫", version=2, valid_from=NOW))

    rows = await active_rows(factory)
    old = rows[0]
    assert old["valid_to"] == NOW + timedelta(seconds=1)
    active = await repo.active(tenant_id="t1", channel_instance_id="w1", agent_id="agent")
    assert len(active) == 1 and active[0].version == 2


async def test_matching_by_topic_prefix(factory: async_sessionmaker[AsyncSession]) -> None:
    repo = SqlAgentKnowledgeRepository(factory)
    await repo.supersede_and_add(make_entry(body="九十四劫那段原话是这样的"))
    await repo.supersede_and_add(make_entry(body="完全无关的另一段话", source_message_id="m2"))

    hits = await repo.matching(
        tenant_id="t1",
        channel_instance_id="w1",
        agent_id="agent",
        text="九十四劫那段你背一下",
    )
    assert [row.body for row in hits] == ["九十四劫那段原话是这样的"]


async def test_forget_leaves_a_tombstone(factory: async_sessionmaker[AsyncSession]) -> None:
    repo = SqlAgentKnowledgeRepository(factory)
    await repo.supersede_and_add(make_entry(body="要忘掉的一段话", source_message_id="m9"))
    assert await repo.forget_by_source(tenant_id="t1", source_message_id="m9") == 1

    assert await repo.active(tenant_id="t1", channel_instance_id="w1", agent_id="agent") == ()
    rows = await active_rows(factory)
    assert rows and rows[0]["valid_to"] is not None


async def test_lock_updates_are_persisted(factory: async_sessionmaker[AsyncSession]) -> None:
    repo = SqlAgentKnowledgeRepository(factory)
    item = make_entry(
        body="我工资八千",
        kind=KnowledgeKind.FACT,
        lock_state=LockState.LOCKED,
        consent=Consent.DENIED,
        sensitivity=Sensitivity.PRIVATE,
    )
    await repo.supersede_and_add(item)
    await repo.set_lock(
        knowledge_id=item.knowledge_id, lock_state=LockState.OPEN, consent=Consent.GRANTED
    )

    found = await repo.active(tenant_id="t1", channel_instance_id="w1", agent_id="agent")
    assert found[0].lock_state is LockState.OPEN
    assert found[0].consent is Consent.GRANTED
