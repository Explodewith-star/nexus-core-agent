"""记忆治理的真实 SQL 验收：候选 → 事实 → 画像渲染。

单元测试用内存替身，证明的是编排逻辑对；这里补的是只有真实数据库才能暴露的
那一类问题：

* ``memory_candidates.resulting_fact_id`` 是外键，指向 ``fact_records``。
  先写候选、后写事实会直接 ``ForeignKeyViolation``——这个顺序错误在内存替身里
  完全看不出来，实测就是这么发现的；
* ``uq_fact_records_active`` 这个部分唯一索引逼着"改口"必须走 supersede：
  想插第二行 ACTIVE 会被数据库拒绝；
* ``describe`` 只应渲染 ACTIVE 事实，被取代的旧值不能出现在画像里。

运行：

    uv run pytest -m integration tests/integration/test_memory_persistence.py
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.identity.api import build_resolve_identity
from nexus.modules.knowledge.api import (
    ConversationMemory,
    ExtractionOutcome,
    build_conversation_memory,
)
from nexus.shared.application.llm import LlmProvider, LlmRequest, LlmResponse, LlmUsage
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
TENANT_ID = "t1"
INSTANCE = "wx-memory"
WXID = "wxid_memory_friend"


class QueueLlm(LlmProvider):
    """按调用顺序依次返回预置的 JSON。"""

    def __init__(self, *payloads: list[dict[str, Any]]) -> None:
        self._queue = [json.dumps({"candidates": list(p)}, ensure_ascii=False) for p in payloads]
        self.calls = 0

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.calls += 1
        body = self._queue.pop(0) if self._queue else json.dumps({"candidates": []})
        return LlmResponse(text=body, model=request.model, usage=LlmUsage(), latency_ms=3)


@pytest.fixture
async def factory():  # type: ignore[no-untyped-def]
    engine = create_engine(get_settings().database_url)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as s:
            await s.execute(text("DELETE FROM memory_candidates"))
            await s.execute(text("DELETE FROM fact_records"))
            await s.execute(
                text("DELETE FROM channel_identities WHERE channel_user_id = :u"), {"u": WXID}
            )
            await s.commit()
        yield session_factory
        async with session_factory() as s:
            await s.execute(text("DELETE FROM memory_candidates"))
            await s.execute(text("DELETE FROM fact_records"))
            await s.execute(
                text("DELETE FROM channel_identities WHERE channel_user_id = :u"), {"u": WXID}
            )
            await s.commit()
    finally:
        await engine.dispose()


def memory_for(factory: async_sessionmaker[AsyncSession], llm: LlmProvider) -> ConversationMemory:
    return build_conversation_memory(
        factory,
        identity=build_resolve_identity(factory),
        llm=llm,
        model="stub",
    )


async def observe(memory: ConversationMemory, text_body: str, at: datetime) -> ExtractionOutcome:
    return await memory.observe(
        tenant_id=TENANT_ID,
        channel_type="wechat_desktop",
        channel_instance_id=INSTANCE,
        channel_user_id=WXID,
        conversation_id=WXID,
        source_message_id=f"{WXID}:{int(at.timestamp())}",
        text=text_body,
        history="",
        occurred_at=at,
        display_name="小鱼",
    )


async def describe(memory: ConversationMemory, at: datetime) -> str:
    return await memory.describe(
        tenant_id=TENANT_ID,
        channel_type="wechat_desktop",
        channel_instance_id=INSTANCE,
        channel_user_id=WXID,
        seen_at=at,
    )


async def active_facts(factory: async_sessionmaker[AsyncSession]) -> list[tuple[str, str]]:
    async with factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT predicate, value FROM fact_records "
                    "WHERE status = 'active' ORDER BY predicate"
                )
            )
        ).all()
    return [(row[0], row[1]) for row in rows]


async def test_candidate_links_to_persisted_fact(factory) -> None:  # type: ignore[no-untyped-def]
    """外键必须能落地：候选里的 resulting_fact_id 要真的指向已存在的事实行。"""
    llm = QueueLlm(
        [
            {
                "predicate": "city",
                "value": "成都",
                "confidence": 0.9,
                "snippet": "我在成都",
            }
        ]
    )
    memory = memory_for(factory, llm)

    outcome = await observe(memory, "我在成都", NOW)

    assert outcome.accepted == 1
    async with factory() as session:
        row = (
            await session.execute(
                text("SELECT resulting_fact_id, source_message_id FROM memory_candidates")
            )
        ).one()
        fact_id = row.resulting_fact_id
        exists = (
            await session.execute(
                text("SELECT count(*) FROM fact_records WHERE fact_id = :f"), {"f": fact_id}
            )
        ).scalar_one()
    assert exists == 1
    assert row.source_message_id == f"{WXID}:{int(NOW.timestamp())}"


async def test_legacy_fact_without_source_message_is_not_injected(factory) -> None:  # type: ignore[no-untyped-def]
    identity = build_resolve_identity(factory)
    identity_id = await identity.resolve(
        tenant_id=TENANT_ID,
        channel_type="wechat_desktop",
        channel_instance_id=INSTANCE,
        channel_user_id=WXID,
        seen_at=NOW,
        display_name="小鱼",
    )
    async with factory() as session:
        await session.execute(
            text(
                "INSERT INTO fact_records "
                "(fact_id, tenant_id, subject_identity_id, predicate, value, status, "
                "valid_from, source_candidate_id) "
                "VALUES ('legacy_fact', :tenant, :identity, 'favorite_food', "
                "'偏爱鸳鸯锅', 'active', :at, 'legacy_candidate')"
            ),
            {"tenant": TENANT_ID, "identity": identity_id, "at": NOW},
        )
        await session.execute(
            text(
                "INSERT INTO memory_candidates "
                "(candidate_id, tenant_id, subject_identity_id, predicate, value, source_kind, "
                "trust_level, stated_by_identity_id, source_ref, text_snippet, occurred_at, "
                "validation_status, validated_at, resulting_fact_id) "
                "VALUES ('legacy_candidate', :tenant, :identity, 'favorite_food', "
                "'偏爱鸳鸯锅', 'message', 2, :identity, :conversation, "
                "'鸳鸯锅比较有力气', :at, 'accepted', :at, 'legacy_fact')"
            ),
            {
                "tenant": TENANT_ID,
                "identity": identity_id,
                "conversation": WXID,
                "at": NOW,
            },
        )
        await session.commit()

    llm = QueueLlm(
        [
            {
                "predicate": "favorite_food",
                "value": "喜欢火锅",
                "snippet": "我喜欢火锅",
            }
        ]
    )
    memory = memory_for(factory, llm)
    profile = await describe(memory, NOW)

    assert profile == ""
    outcome = await observe(memory, "我喜欢火锅", NOW + timedelta(minutes=1))
    assert outcome.accepted == 1
    refreshed = await describe(memory, NOW + timedelta(minutes=2))
    assert "喜欢火锅" in refreshed
    assert "偏爱鸳鸯锅" not in refreshed
    # The legacy alias is retained in storage. Disclosure requires a sourced canonical fact.
    assert set(await active_facts(factory)) == {
        ("favorite_food", "偏爱鸳鸯锅"),
        ("food_preference", "喜欢火锅"),
    }


async def test_identity_is_stable_across_observations(factory) -> None:  # type: ignore[no-untyped-def]
    """同一个人反复出现只能有一个身份，否则画像会被拆成好几份。"""
    llm = QueueLlm(
        [{"predicate": "city", "value": "成都", "snippet": "我在成都"}],
        [{"predicate": "interest", "value": "摄影", "snippet": "我最近在学摄影"}],
    )
    memory = memory_for(factory, llm)

    await observe(memory, "我在成都", NOW)
    await observe(memory, "我最近在学摄影", NOW + timedelta(minutes=1))

    async with factory() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM channel_identities WHERE channel_user_id = :u"),
                {"u": WXID},
            )
        ).scalar_one()
        subjects = (
            await session.execute(text("SELECT DISTINCT subject_identity_id FROM fact_records"))
        ).all()
    assert count == 1
    assert len(subjects) == 1


async def test_changed_scalar_supersedes_and_profile_follows(factory) -> None:  # type: ignore[no-untyped-def]
    """改口要保留旧行并关闭有效期，画像只呈现新值。"""
    llm = QueueLlm(
        [{"predicate": "city", "value": "成都", "snippet": "我在成都"}],
        [{"predicate": "city", "value": "杭州", "snippet": "我搬到杭州了"}],
    )
    memory = memory_for(factory, llm)

    await observe(memory, "我在成都", NOW)
    await observe(memory, "我搬到杭州了", NOW + timedelta(minutes=5))

    assert await active_facts(factory) == [("city", "杭州")]
    async with factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT value, status, valid_to FROM fact_records "
                    "WHERE predicate = 'city' ORDER BY valid_from"
                )
            )
        ).all()
    assert [(row[0], row[1]) for row in rows] == [("成都", "superseded"), ("杭州", "active")]
    assert rows[0][2] is not None

    profile = await describe(memory, NOW + timedelta(minutes=6))
    assert "杭州" in profile
    assert "成都" not in profile


async def test_partial_unique_index_forbids_two_active_rows(factory) -> None:  # type: ignore[no-untyped-def]
    """同一个集合成员在同一 scope 下只允许一条 ACTIVE。"""
    llm = QueueLlm([{"predicate": "interest", "value": "摄影", "snippet": "我最近在学摄影"}])
    memory = memory_for(factory, llm)
    await observe(memory, "我最近在学摄影", NOW)

    async with factory() as session:
        identity_id = (
            await session.execute(text("SELECT subject_identity_id FROM fact_records LIMIT 1"))
        ).scalar_one()
        with pytest.raises(Exception) as excinfo:
            await session.execute(
                text(
                    "INSERT INTO fact_records (fact_id, tenant_id, subject_identity_id, predicate, "
                    "value, status, valid_from, source_candidate_id, sensitivity, confidence) "
                    "VALUES ('fact_dup', :t, :s, 'interest', '摄影', 'active', :now, "
                    "'cand_dup', 'internal', 1.0)"
                ),
                {"t": TENANT_ID, "s": identity_id, "now": NOW + timedelta(hours=1)},
            )
        await session.rollback()
    assert "uq_fact_records_active" in str(excinfo.value)


async def test_set_predicate_grows_by_union(factory) -> None:  # type: ignore[no-untyped-def]
    """每个爱好有独立来源，两条有效记录共同构成集合。"""
    llm = QueueLlm(
        [{"predicate": "interest", "value": "摄影", "snippet": "我最近在学摄影"}],
        [{"predicate": "interest", "value": "骑行", "snippet": "我还喜欢骑行"}],
    )
    memory = memory_for(factory, llm)

    await observe(memory, "我最近在学摄影", NOW)
    await observe(memory, "对了我还喜欢骑行", NOW + timedelta(minutes=2))

    assert set(await active_facts(factory)) == {("interest", "摄影"), ("interest", "骑行")}
    async with factory() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM fact_records WHERE predicate = 'interest'")
            )
        ).scalar_one()
    assert count == 2


async def test_sensitive_text_is_redacted_before_storage(factory) -> None:  # type: ignore[no-untyped-def]
    """原文里的手机号绝不能被写进候选表。"""
    llm = QueueLlm(
        [
            {
                "predicate": "interest",
                "value": "吉他",
                "snippet": "我电话 13812345678，最近开始学吉他",
            }
        ]
    )
    memory = memory_for(factory, llm)

    await observe(memory, "我电话 13812345678，最近开始学吉他", NOW)

    async with factory() as session:
        snippet = (
            await session.execute(text("SELECT text_snippet FROM memory_candidates"))
        ).scalar_one()
    assert "13812345678" not in snippet
    assert "吉他" in snippet
