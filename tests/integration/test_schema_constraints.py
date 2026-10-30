"""数据库约束测试（需要真实 PostgreSQL）。

设计文档第 6 节要求：**每条 CHECK / UNIQUE 都要有一条"故意违反"的测试**，
否则约束是否真的生效无人知晓。

运行：

    uv run pytest -m integration
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)


@pytest.fixture
async def session():  # type: ignore[no-untyped-def]
    """每个测试独立引擎与事务；测试从不 commit，退出即回滚干净。"""
    engine = create_engine(get_settings().database_url)
    factory = create_session_factory(engine)
    try:
        async with factory() as s:
            yield s
            await s.rollback()
    finally:
        await engine.dispose()


async def _seed_identity(session: AsyncSession, identity_id: str = "id-a") -> None:
    await session.execute(
        text("INSERT INTO persons (person_id, tenant_id) VALUES (:p, 't1') ON CONFLICT DO NOTHING"),
        {"p": "person-1"},
    )
    await session.execute(
        text(
            "INSERT INTO channel_identities "
            "(identity_id, tenant_id, person_id, channel_type,"
            " channel_instance_id, channel_user_id) "
            "VALUES (:i, 't1', 'person-1', 'wechat_desktop', 'wx-1', :u) "
            "ON CONFLICT DO NOTHING"
        ),
        {"i": identity_id, "u": f"user-{identity_id}"},
    )


async def _insert_fact(
    session: AsyncSession,
    *,
    fact_id: str,
    predicate: str = "city",
    value: str = "北京",
    status: str = "active",
    valid_to: datetime | None = None,
    superseded_by: str | None = None,
) -> None:
    await session.execute(
        text(
            "INSERT INTO fact_records "
            "(fact_id, tenant_id, subject_identity_id, predicate, value, status,"
            " valid_from, valid_to, superseded_by_id, source_candidate_id) "
            "VALUES (:f, 't1', 'id-a', :pr, :v, :st, :vf, :vt, :sb, 'cand-1')"
        ),
        {
            "f": fact_id,
            "pr": predicate,
            "v": value,
            "st": status,
            "vf": NOW,
            "vt": valid_to,
            "sb": superseded_by,
        },
    )


# --------------------------------------------------------------------- 事实约束


async def test_second_active_fact_for_same_key_is_rejected(session: AsyncSession) -> None:
    """部分唯一索引：同一 (tenant, subject, predicate) 至多一条 active。"""
    await _seed_identity(session)
    await _insert_fact(session, fact_id="f1")
    await session.flush()

    with pytest.raises(IntegrityError):
        await _insert_fact(session, fact_id="f2", value="上海")
        await session.flush()
    await session.rollback()


async def test_superseded_fact_can_coexist_with_active(session: AsyncSession) -> None:
    """supersede 的真实顺序：先停止旧事实的 active 状态，再插入新事实。

    外键是 DEFERRABLE INITIALLY DEFERRED，所以 ``superseded_by_id`` 可以
    在插入时指向尚不存在的事实，事务提交时才校验。
    若外键是立即检查的，这里无法在一个事务内完成（先插新事实会违反
    active 部分唯一索引，先标旧事实又引用了不存在的 ID）。
    """
    await _seed_identity(session)
    await _insert_fact(session, fact_id="f1")
    await session.flush()

    await session.execute(
        text(
            "UPDATE fact_records SET status='superseded', valid_to=:vt,"
            " superseded_by_id='f2' WHERE fact_id='f1'"
        ),
        {"vt": NOW + timedelta(days=1)},
    )
    await _insert_fact(session, fact_id="f2", value="上海")
    await session.flush()

    rows = (
        (
            await session.execute(
                text("SELECT status FROM fact_records WHERE predicate='city' ORDER BY fact_id")
            )
        )
        .scalars()
        .all()
    )
    assert sorted(rows) == ["active", "superseded"]


async def test_active_fact_with_valid_to_is_rejected(session: AsyncSession) -> None:
    await _seed_identity(session)

    with pytest.raises(IntegrityError):
        await _insert_fact(session, fact_id="f1", status="active", valid_to=NOW)
        await session.flush()


async def test_superseded_without_successor_is_rejected(session: AsyncSession) -> None:
    await _seed_identity(session)

    with pytest.raises(IntegrityError):
        await _insert_fact(
            session, fact_id="f1", status="superseded", valid_to=NOW, superseded_by=None
        )
        await session.flush()


async def test_confidence_out_of_range_is_rejected(session: AsyncSession) -> None:
    await _seed_identity(session)

    with pytest.raises(IntegrityError):
        await session.execute(
            text(
                "INSERT INTO fact_records "
                "(fact_id, tenant_id, subject_identity_id, predicate, value, status,"
                " valid_from, source_candidate_id, confidence) "
                "VALUES ('f1','t1','id-a','city','北京','active',:vf,'c',1.5)"
            ),
            {"vf": NOW},
        )
        await session.flush()


# --------------------------------------------------------------------- 预算约束


async def _seed_conversation(session: AsyncSession, conversation_id: str = "c1") -> None:
    await session.execute(
        text(
            "INSERT INTO conversations "
            "(conversation_id, tenant_id, channel_type, channel_instance_id, kind) "
            "VALUES (:c, 't1', 'wechat_desktop', 'wx-1', 'group') ON CONFLICT DO NOTHING"
        ),
        {"c": conversation_id},
    )


async def test_energy_above_max_is_rejected(session: AsyncSession) -> None:
    await _seed_conversation(session)

    with pytest.raises(IntegrityError):
        await session.execute(
            text(
                "INSERT INTO autonomy_budgets "
                "(conversation_id, tenant_id, energy, last_refill_at, max_energy,"
                " regen_per_minute, busy_threshold) "
                "VALUES ('c1','t1',120,:now,100,1,20)"
            ),
            {"now": NOW},
        )
        await session.flush()


async def test_negative_energy_is_rejected(session: AsyncSession) -> None:
    await _seed_conversation(session, "c2")

    with pytest.raises(IntegrityError):
        await session.execute(
            text(
                "INSERT INTO autonomy_budgets "
                "(conversation_id, tenant_id, energy, last_refill_at, max_energy,"
                " regen_per_minute, busy_threshold) "
                "VALUES ('c2','t1',-1,:now,100,1,20)"
            ),
            {"now": NOW},
        )
        await session.flush()


async def test_valid_budget_is_accepted(session: AsyncSession) -> None:
    await _seed_conversation(session, "c3")

    await session.execute(
        text(
            "INSERT INTO autonomy_budgets "
            "(conversation_id, tenant_id, energy, last_refill_at, max_energy,"
            " regen_per_minute, busy_threshold) "
            "VALUES ('c3','t1',50,:now,100,1,20)"
        ),
        {"now": NOW},
    )
    await session.flush()

    energy = await session.scalar(
        text("SELECT energy FROM autonomy_budgets WHERE conversation_id='c3'")
    )
    assert energy == 50


# --------------------------------------------------------------------- 身份约束


async def test_duplicate_channel_identity_is_rejected(session: AsyncSession) -> None:
    await _seed_identity(session, "id-dup-1")
    await session.flush()

    with pytest.raises(IntegrityError):
        await session.execute(
            text(
                "INSERT INTO channel_identities "
                "(identity_id, tenant_id, channel_type, channel_instance_id, channel_user_id) "
                "VALUES ('id-dup-2','t1','wechat_desktop','wx-1','user-id-dup-1')"
            )
        )
        await session.flush()


async def test_merged_person_is_not_deleted(session: AsyncSession) -> None:
    """合并必须可撤销：旧 person 保留，只指向保留者。"""
    await session.execute(text("INSERT INTO persons (person_id, tenant_id) VALUES ('p-keep','t1')"))
    await session.execute(
        text("INSERT INTO persons (person_id, tenant_id) VALUES ('p-merged','t1')")
    )
    await session.execute(
        text("UPDATE persons SET merged_into='p-keep' WHERE person_id='p-merged'")
    )
    await session.flush()

    count = await session.scalar(text("SELECT count(*) FROM persons WHERE tenant_id='t1'"))
    assert count is not None and count >= 2


# --------------------------------------------------------------------- 候选约束


async def test_trust_level_out_of_range_is_rejected(session: AsyncSession) -> None:
    with pytest.raises(IntegrityError):
        await session.execute(
            text(
                "INSERT INTO memory_candidates "
                "(candidate_id, tenant_id, subject_identity_id, predicate, value,"
                " source_kind, trust_level, occurred_at) "
                "VALUES ('cand-x','t1','id-a','likes','茶','message',9,:now)"
            ),
            {"now": NOW},
        )
        await session.flush()


async def test_validation_reasons_array_is_queryable(session: AsyncSession) -> None:
    """TEXT[] 的核心用途：按原因筛选。"""
    await session.execute(
        text(
            "INSERT INTO memory_candidates "
            "(candidate_id, tenant_id, subject_identity_id, predicate, value,"
            " source_kind, trust_level, occurred_at, validation_status, validation_reasons) "
            "VALUES ('cand-arr','t1','id-a','likes','茶','message',5,:now,'rejected',"
            " ARRAY['model_inference_never_fact'])"
        ),
        {"now": NOW},
    )
    await session.flush()

    hit = await session.scalar(
        text(
            "SELECT candidate_id FROM memory_candidates "
            "WHERE 'model_inference_never_fact' = ANY(validation_reasons)"
        )
    )
    assert hit == "cand-arr"


# --------------------------------------------------------------------- 向量


async def test_embedding_wrong_dimension_is_rejected(session: AsyncSession) -> None:
    with pytest.raises((IntegrityError, DBAPIError)):
        await session.execute(
            text(
                "INSERT INTO embeddings "
                "(tenant_id, object_type, object_id, model_id, model_revision,"
                " dimension, embedding, content_hash) "
                "VALUES ('t1','message','m1','bge-m3','r1',768,:vec,'h')"
            ),
            {"vec": "[" + ",".join(["0.1"] * 768) + "]"},
        )
        await session.flush()


async def test_embedding_upsert_by_model_revision(session: AsyncSession) -> None:
    """同一对象不同模型版本可以共存，这是双索引迁移的前提。"""
    vec = "[" + ",".join(["0.1"] * 1024) + "]"
    for rev in ("rev-1", "rev-2"):
        await session.execute(
            text(
                "INSERT INTO embeddings "
                "(tenant_id, object_type, object_id, model_id, model_revision,"
                " dimension, embedding, content_hash) "
                "VALUES ('t1','message','m-emb','bge-m3',:rev,1024,:vec,'h') "
                "ON CONFLICT ON CONSTRAINT uq_embeddings_object DO NOTHING"
            ),
            {"rev": rev, "vec": vec},
        )
    await session.flush()

    count = await session.scalar(text("SELECT count(*) FROM embeddings WHERE object_id='m-emb'"))
    assert count == 2


# --------------------------------------------------------------------- 审计


async def test_audit_log_accepts_insert(session: AsyncSession) -> None:
    await session.execute(
        text(
            "INSERT INTO audit_log (tenant_id, actor_type, action, outcome) "
            "VALUES ('t1','agent','reply_blocked','blocked')"
        )
    )
    await session.flush()

    outcome = await session.scalar(
        text("SELECT outcome FROM audit_log WHERE action='reply_blocked' LIMIT 1")
    )
    assert outcome == "blocked"


# --------------------------------------------------------------------- 遗忘


async def test_forget_request_records_targets(session: AsyncSession) -> None:
    await session.execute(
        text(
            "INSERT INTO forget_requests "
            "(tenant_id, subject_identity_id, targets, completed_targets) "
            "VALUES ('t1','id-a',ARRAY['structured_fact','vector_index'],ARRAY[]::text[])"
        )
    )
    await session.flush()

    targets = await session.scalar(
        text("SELECT targets FROM forget_requests WHERE subject_identity_id='id-a' LIMIT 1")
    )
    assert set(targets) == {"structured_fact", "vector_index"}


# --------------------------------------------------------------------- 时间语义


async def test_valid_to_must_be_after_valid_from(session: AsyncSession) -> None:
    await _seed_identity(session, "id-time")

    with pytest.raises(IntegrityError):
        await session.execute(
            text(
                "INSERT INTO fact_records "
                "(fact_id, tenant_id, subject_identity_id, predicate, value, status,"
                " valid_from, valid_to, superseded_by_id, source_candidate_id) "
                "VALUES ('f-time','t1','id-time','city','北京','superseded',:vf,:vt,'x','c')"
            ),
            {"vf": NOW, "vt": NOW - timedelta(days=1)},
        )
        await session.flush()
