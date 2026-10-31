"""身份解析的真实数据库验收。

要证的核心是一条**只有真库才会暴露**的性质：

``(tenant, instance, channel_user)`` 上有唯一约束，``ensure`` 冲突时走
``DO UPDATE``——它**不改主键**。所以如果这次派生出的 identity_id 与既有行不同
（命名空间常量变过、或该坐标由别的路径登记过），``resolve`` 必须返回**既有行的 ID**。
返回派生值的话，调用方会拿着"库里不存在"的 ID 去写 ``fact_records``，
症状是外键失败——而内存替身永远抓不到这个。

运行：

    uv run pytest -m integration tests/integration/test_identity_resolution.py
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.identity.api import build_resolve_identity
from nexus.modules.identity.domain.identity import derive_identity_id
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 31, 23, 30, tzinfo=UTC)
TENANT = "t1"
INSTANCE = "wx-identity"
WXID = "wxid_identity_test"


@pytest.fixture
async def factory():  # type: ignore[no-untyped-def]
    engine = create_engine(get_settings().database_url)
    session_factory = create_session_factory(engine)
    try:
        await _cleanup(session_factory)
        yield session_factory
        await _cleanup(session_factory)
    finally:
        await engine.dispose()


async def _cleanup(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        await session.execute(text("DELETE FROM fact_records WHERE tenant_id = :t"), {"t": TENANT})
        await session.execute(
            text(
                "DELETE FROM channel_identities WHERE tenant_id = :t AND channel_instance_id = :i"
            ),
            {"t": TENANT, "i": INSTANCE},
        )
        await session.commit()


async def _resolve(
    factory: async_sessionmaker[AsyncSession], *, display_name: str | None = None
) -> str:
    return await build_resolve_identity(factory).resolve(
        tenant_id=TENANT,
        channel_type="wechat_desktop",
        channel_instance_id=INSTANCE,
        channel_user_id=WXID,
        seen_at=NOW,
        display_name=display_name,
    )


async def test_same_coordinates_resolve_to_one_identity(factory) -> None:  # type: ignore[no-untyped-def]
    first = await _resolve(factory, display_name="小鱼")
    second = await _resolve(factory)

    assert first == second
    async with factory() as session:
        count = (
            await session.execute(
                text(
                    "SELECT count(*) FROM channel_identities "
                    "WHERE tenant_id = :t AND channel_instance_id = :i"
                ),
                {"t": TENANT, "i": INSTANCE},
            )
        ).scalar_one()
    assert count == 1


async def test_resolve_returns_the_row_that_actually_exists(factory) -> None:  # type: ignore[no-untyped-def]
    """外部坐标已被别的 ID 占用时，必须以既有行为准。

    这条是"身份不分叉"的底线：分叉之后同一个人会有两份画像，而
    ``fact_records`` 还会因为外键直接写不进去。
    """
    legacy_id = "idn_legacy_row"
    async with factory() as session:
        await session.execute(
            text(
                "INSERT INTO channel_identities (identity_id, tenant_id, channel_type, "
                "channel_instance_id, channel_user_id, display_name, first_seen_at, last_seen_at) "
                "VALUES (:i, :t, 'wechat_desktop', :inst, :u, '旧名字', :n, :n)"
            ),
            {"i": legacy_id, "t": TENANT, "inst": INSTANCE, "u": WXID, "n": NOW},
        )
        await session.commit()

    resolved = await _resolve(factory, display_name="新名字")

    assert resolved == legacy_id, "必须返回库里那行的 ID，而不是新派生的"
    async with factory() as session:
        count = (
            await session.execute(
                text(
                    "SELECT count(*) FROM channel_identities "
                    "WHERE tenant_id = :t AND channel_instance_id = :i"
                ),
                {"t": TENANT, "i": INSTANCE},
            )
        ).scalar_one()
    assert count == 1, "不能因为 ID 不同就插第二行"


async def test_resolved_identity_is_usable_as_foreign_key(factory) -> None:  # type: ignore[no-untyped-def]
    """解析出来的 ID 必须能直接写进 ``fact_records``——这是它存在的唯一理由。"""
    legacy_id = "idn_legacy_fk"
    async with factory() as session:
        await session.execute(
            text(
                "INSERT INTO channel_identities (identity_id, tenant_id, channel_type, "
                "channel_instance_id, channel_user_id, display_name, first_seen_at, last_seen_at) "
                "VALUES (:i, :t, 'wechat_desktop', :inst, :u, '旧名字', :n, :n)"
            ),
            {"i": legacy_id, "t": TENANT, "inst": INSTANCE, "u": WXID, "n": NOW},
        )
        await session.commit()

    resolved = await _resolve(factory)
    async with factory() as session:
        await session.execute(
            text(
                "INSERT INTO fact_records (fact_id, tenant_id, subject_identity_id, predicate, "
                "value, status, valid_from, source_candidate_id, sensitivity, confidence) "
                "VALUES ('f_fk', :t, :i, 'city', '成都', 'active', :n, 'c1', 'internal', 1.0)"
            ),
            {"t": TENANT, "i": resolved, "n": NOW},
        )
        await session.commit()


def test_derived_id_is_deterministic() -> None:
    """派生必须是纯函数：同一坐标永远同一 ID，否则身份会随进程重启而漂移。"""
    first = derive_identity_id(tenant_id=TENANT, channel_instance_id=INSTANCE, channel_user_id=WXID)
    second = derive_identity_id(
        tenant_id=TENANT, channel_instance_id=INSTANCE, channel_user_id=WXID
    )

    assert first == second
    assert first.startswith("idn_")
    assert first != derive_identity_id(
        tenant_id=TENANT, channel_instance_id=INSTANCE, channel_user_id="另一个"
    )
