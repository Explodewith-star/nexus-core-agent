"""``person_aliases`` 的真实 Postgres 行为（自带容器，绝不碰生产库）。

为什么必须用真库：幂等写入依赖**主键冲突 + ``DO UPDATE`` 不改主键**，
``resolve`` 依赖部分条件（``valid_to IS NULL``）的过滤。内存替身对这两点一无所知。
真机上的后果很具体：同一个人在分叉后的两份画像，以及"介绍过的人"永远认不出来。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import TypedDict

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import ExecWaitStrategy

from nexus.modules.conversation.infrastructure.aliases import SqlPersonAliasRepository
from nexus.shared.infra.db import Base

NOW = datetime(2026, 11, 18, 9, 22, tzinfo=UTC)


@pytest.fixture(scope="module")
def aliases_database_url() -> Iterator[str]:
    container = (
        DockerContainer("pgvector/pgvector:pg17")
        .with_env("POSTGRES_USER", "aliases_test")
        .with_env("POSTGRES_PASSWORD", "isolated_test_only")
        .with_env("POSTGRES_DB", "aliases_test")
        .with_exposed_ports(5432)
        .waiting_for(ExecWaitStrategy(["pg_isready", "-h", "127.0.0.1"]))
    )
    with container:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(5432)
        yield f"postgresql+asyncpg://aliases_test:isolated_test_only@{host}:{port}/aliases_test"


@pytest.fixture
async def factory(aliases_database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    schema = f"aliases_test_{uuid.uuid4().hex}"
    admin = create_async_engine(aliases_database_url)
    async with admin.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        aliases_database_url, connect_args={"server_settings": {"search_path": schema}}
    )
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda sync: Base.metadata.create_all(
                    sync,
                    tables=[
                        Base.metadata.tables[name] for name in ("person_aliases", "inbound_events")
                    ],
                )
            )
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


async def test_bound_alias_resolves_to_the_person(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    repo = SqlPersonAliasRepository(factory)
    added = await repo.bind(
        tenant_id="t1",
        channel_instance_id="w1",
        aliases=("松洋师傅", "孬蛋"),
        channel_user_id="wxid_songyang",
        source_message_id="m1",
        at=NOW,
    )
    assert added == 2
    assert await repo.resolve(tenant_id="t1", channel_instance_id="w1", alias=" 孬蛋 ") == (
        "wxid_songyang",
    )


async def test_group_alias_prefers_scoped_confirmation_over_unverified_history(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    repo = SqlPersonAliasRepository(factory)

    class AliasScope(TypedDict):
        tenant_id: str
        channel_instance_id: str

    scope: AliasScope = {"tenant_id": "t1", "channel_instance_id": "w1"}
    async with factory() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO inbound_events"
                " (event_id, tenant_id, channel_type, channel_instance_id, conversation_id,"
                " message_id, event_type, occurred_at, idempotency_key, payload)"
                " VALUES ('e1', 't1', 'wechat', 'w1', 'room-a', 'm1', 'message', now(), 'm1', '{}')"
            )
        )
    await repo.bind(
        **scope, aliases=("老鹅",), channel_user_id="star", source_message_id="m1", at=NOW
    )
    assert await repo.resolve(**scope, alias="老鹅", conversation_id="room-a") == ()
    await repo.retire(**scope, alias="老鹅", at=NOW)
    async with factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE person_aliases SET source_message_id = 'operator-alias:room-a:retired'"
                " WHERE channel_user_id = 'star'"
            )
        )
    await repo.bind(
        **scope,
        aliases=("老鹅",),
        channel_user_id="goose",
        source_message_id="operator-alias:room-a:confirmed",
        at=NOW,
    )
    await repo.bind(
        **scope,
        aliases=("老鹅",),
        channel_user_id="star",
        source_message_id="m1",
        at=NOW + timedelta(days=1),
    )
    assert await repo.resolve(**scope, alias="老鹅", conversation_id="room-a") == ("goose",)
    assert await repo.resolve(**scope, alias="老鹅", conversation_id="room-b") == ()
    assert await repo.resolve(**scope, alias="老鹅") == ("goose",)


async def test_rebinding_the_same_alias_is_idempotent(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """同一个介绍说两次不能变成两行——否则"她认识几个人"会虚高。"""
    repo = SqlPersonAliasRepository(factory)
    first = await repo.bind(
        tenant_id="t1",
        channel_instance_id="w1",
        aliases=("孬蛋",),
        channel_user_id="wxid_songyang",
        source_message_id="m1",
        at=NOW,
    )
    second = await repo.bind(
        tenant_id="t1",
        channel_instance_id="w1",
        aliases=("孬蛋",),
        channel_user_id="wxid_songyang",
        source_message_id="m2",
        at=NOW + timedelta(minutes=5),
    )
    assert (first, second) == (1, 0)
    aliases = await repo.aliases_of(
        tenant_id="t1", channel_instance_id="w1", channel_user_id="wxid_songyang"
    )
    assert [item.alias for item in aliases] == ["孬蛋"]


async def test_retired_alias_stops_resolving_but_history_survives(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """改口（"以后别叫孬蛋了"）走墓碑，不物理删：历史消息里那个称呼还要能解释。"""
    repo = SqlPersonAliasRepository(factory)
    await repo.bind(
        tenant_id="t1",
        channel_instance_id="w1",
        aliases=("孬蛋",),
        channel_user_id="wxid_songyang",
        source_message_id="m1",
        at=NOW,
    )
    retired = await repo.retire(
        tenant_id="t1", channel_instance_id="w1", alias="孬蛋", at=NOW + timedelta(days=1)
    )
    assert retired == 1
    assert await repo.resolve(tenant_id="t1", channel_instance_id="w1", alias="孬蛋") == ()
    assert (
        await repo.aliases_of(
            tenant_id="t1", channel_instance_id="w1", channel_user_id="wxid_songyang"
        )
        == ()
    )


async def test_reintroducing_a_retired_alias_revives_it(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    repo = SqlPersonAliasRepository(factory)
    await repo.bind(
        tenant_id="t1",
        channel_instance_id="w1",
        aliases=("孬蛋",),
        channel_user_id="wxid_songyang",
        source_message_id="m1",
        at=NOW,
    )
    await repo.retire(
        tenant_id="t1", channel_instance_id="w1", alias="孬蛋", at=NOW + timedelta(days=1)
    )
    await repo.bind(
        tenant_id="t1",
        channel_instance_id="w1",
        aliases=("孬蛋",),
        channel_user_id="wxid_songyang",
        source_message_id="m9",
        at=NOW + timedelta(days=2),
    )
    assert await repo.resolve(tenant_id="t1", channel_instance_id="w1", alias="孬蛋") == (
        "wxid_songyang",
    )


async def test_same_alias_may_point_at_two_people(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """两个群都有"老王"是常态。这一层不猜，全给出来由调用方按上下文取舍。"""
    repo = SqlPersonAliasRepository(factory)
    for index, channel_user_id in enumerate(("wxid_a", "wxid_b"), start=1):
        await repo.bind(
            tenant_id="t1",
            channel_instance_id="w1",
            aliases=("老王",),
            channel_user_id=channel_user_id,
            source_message_id=f"m{index}",
            at=NOW + timedelta(minutes=index),
        )
    assert set(await repo.resolve(tenant_id="t1", channel_instance_id="w1", alias="老王")) == {
        "wxid_a",
        "wxid_b",
    }


async def test_real_introduction_is_learned_at_ingest(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """真机原话走一遍「落库即学」：这是 TD-11 的验收口径。

    内存替身抓不到"介绍句抽得出来但写不进表"这一类问题——`person_aliases`
    建表以来 0 行就是这么来的（抽取成功、绑定没发生）。
    """
    from nexus.modules.conversation.application.naming import NamingObservation, SpeakerNaming

    repo = SqlPersonAliasRepository(factory)
    naming = SpeakerNaming(aliases=repo, agent_channel_user_id="wxid_agent")

    await naming.observe(
        NamingObservation(
            tenant_id="t1",
            channel_type="wechat_desktop",
            channel_instance_id="w1",
            message_id="c-group-1:23241",
            sender_channel_user_id="wxid_owner",
            occurred_at=NOW,
            text="@我真的不是肥鱼 给你介绍一下 这是萝莉 你可以叫他少萝 @茶云",
            mention_channel_user_ids=("wxid_agent", "wxid_chayun"),
        )
    )

    assert set(await repo.resolve(tenant_id="t1", channel_instance_id="w1", alias="萝莉")) == {
        "wxid_chayun"
    }
    assert {
        item.alias
        for item in await repo.aliases_of(
            tenant_id="t1", channel_instance_id="w1", channel_user_id="wxid_chayun"
        )
    } == {"萝莉", "少萝"}


async def test_self_introduction_is_learned_from_a_long_sentence(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """「我是松洋，你也可以叫我孬蛋，肥鱼师傅」——旧规则整句都认不出来。"""
    from nexus.modules.conversation.application.naming import NamingObservation, SpeakerNaming

    repo = SqlPersonAliasRepository(factory)
    naming = SpeakerNaming(aliases=repo, agent_channel_user_id="wxid_agent")

    await naming.observe(
        NamingObservation(
            tenant_id="t1",
            channel_type="wechat_desktop",
            channel_instance_id="w1",
            message_id="c-group-1:42",
            sender_channel_user_id="wxid_songyang",
            occurred_at=NOW,
            text="@- 我是松洋，你也可以叫我孬蛋，肥鱼师傅",
            display_name="李孬蛋",
        )
    )

    assert set(await repo.resolve(tenant_id="t1", channel_instance_id="w1", alias="孬蛋")) == {
        "wxid_songyang"
    }
    assert set(await repo.resolve(tenant_id="t1", channel_instance_id="w1", alias="李孬蛋")) == {
        "wxid_songyang"
    }
