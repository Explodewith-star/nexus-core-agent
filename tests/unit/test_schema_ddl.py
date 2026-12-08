"""数据库模型的结构校验（不依赖数据库）。

目的：在没有 PostgreSQL 的机器上也能发现模型级错误，并锁定关键约束决策。

这里的断言是**故意的白名单**：新增表必须同步更新，避免"忘了建表"
或"误加表"悄无声息地通过。
"""

from __future__ import annotations

from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.ddl import CreateIndex, CreateTable

# 必须导入，否则 Base.metadata 为空（ORM 模型靠导入注册）
from nexus.modules.access.infrastructure import models as access_models  # noqa: F401
from nexus.modules.conversation.infrastructure import (  # noqa: F401
    models,
    task_models,
)
from nexus.modules.identity.infrastructure import models as identity_models  # noqa: F401
from nexus.modules.knowledge.infrastructure import models as knowledge_models  # noqa: F401
from nexus.shared.infra import audit, llm_call_ledger, outbox  # noqa: F401
from nexus.shared.infra.db import Base

EXPECTED_TABLES = {
    # conversation
    "conversations",
    "inbound_events",
    "messages",
    "group_memory_learning_choices",
    "autonomy_budgets",
    "chat_actions",
    "episode_records",
    "episode_sources",
    "episode_source_blocks",
    "episode_privacy",
    "episode_usage",
    "social_names",
    "social_relationships",
    "social_deliveries",
    "social_delivery_sources",
    "conversation_task_lanes",
    "conversation_tasks",
    # conversation · 跨会话记忆（C1）
    "person_encounters",
    "persona_role_bindings",
    "persona_role_grants",
    # 按人聚合的投影（熟人册读它）。可重建，见 rebuild_person_summaries.py。
    "person_summaries",
    # 她的表情架：见过什么、收过什么、为什么收（V2.0）。
    "agent_stickers",
    # conversation · 人物称呼（G4）
    "person_aliases",
    # conversation · 授知与分寸（D1/D2）
    "agent_knowledge",
    "agent_teaching_pending",
    # conversation · 心智状态（M1-M6）
    "agent_moods",
    "agent_preferences",
    "relationship_states",
    "agent_thoughts",
    "agent_reflections",
    "agent_reflection_sources",
    "agent_preference_sources",
    "nudge_log",
    # access
    "access_roles",
    "chat_grants",
    "admin_commands",
    "access_policy_state",
    # identity
    "persons",
    "channel_identities",
    # knowledge
    "fact_records",
    "memory_candidates",
    "memory_source_invalidations",
    "commitment_records",
    "forget_requests",
    "embeddings",
    # governance
    "audit_log",
    # shared
    "outbox",
    "llm_calls",
}


def test_all_tables_registered() -> None:
    assert set(Base.metadata.tables) == EXPECTED_TABLES


def test_tables_render_for_postgres_dialect() -> None:
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    for table in Base.metadata.sorted_tables:
        assert "CREATE TABLE" in str(CreateTable(table).compile(dialect=dialect))
        for index in table.indexes:
            # 唯一索引渲染为 CREATE UNIQUE INDEX
            assert "INDEX" in str(CreateIndex(index).compile(dialect=dialect))


# --------------------------------------------------------------------- 幂等


def test_idempotency_unique_constraint_exists() -> None:
    table = Base.metadata.tables["inbound_events"]
    names = {constraint.name for constraint in table.constraints if constraint.name}

    assert "uq_inbound_events_idempotency" in names


def test_messages_sequence_index_is_not_unique() -> None:
    """序号重复由幂等键负责去重；此处不能加唯一约束，否则整笔事件会失败。"""
    table = Base.metadata.tables["messages"]
    index = next(i for i in table.indexes if i.name == "ix_messages_conversation_sequence")

    assert index.unique is False


# --------------------------------------------------------------------- 事实


def test_active_fact_unique_index_is_partial() -> None:
    """同一 (tenant, subject, predicate) 至多一条 active，由部分唯一索引强制。"""
    table = Base.metadata.tables["fact_records"]
    index = next(i for i in table.indexes if i.name == "uq_fact_records_active")

    assert index.unique is True
    assert index.dialect_options["postgresql"].get("where") is not None


def test_fact_self_references_are_deferrable() -> None:
    """supersede 必须在同一事务内完成：先停旧事实、再插新事实。

    外键若立即检查，这个顺序无论如何都无法成立。
    """
    table = Base.metadata.tables["fact_records"]
    for name in ("supersedes_id", "superseded_by_id"):
        fks = [fk for fk in table.foreign_keys if fk.parent.name == name]
        assert fks, name
        assert fks[0].deferrable is True, name
        assert fks[0].initially == "DEFERRED", name


# --------------------------------------------------------------------- 预算


def test_autonomy_budget_has_range_checks() -> None:
    table = Base.metadata.tables["autonomy_budgets"]
    names = {constraint.name for constraint in table.constraints if constraint.name}

    assert "ck_autonomy_energy_range" in names
    assert "ck_autonomy_regen_nonneg" in names


# --------------------------------------------------------------------- 候选


def test_candidate_reasons_use_array_type() -> None:
    """validation_reasons 必须是数组，JSONB 无法用 = ANY(...) 查询。"""
    from sqlalchemy.dialects.postgresql import ARRAY

    column = Base.metadata.tables["memory_candidates"].c.validation_reasons

    assert isinstance(column.type, ARRAY)


def test_candidate_trust_level_range_check() -> None:
    table = Base.metadata.tables["memory_candidates"]
    names = {constraint.name for constraint in table.constraints if constraint.name}

    assert "ck_candidate_trust" in names


def test_memory_candidate_tracks_the_source_message() -> None:
    column = Base.metadata.tables["memory_candidates"].c.source_message_id

    assert column.nullable is True


def test_commitment_records_are_conversation_scoped_and_confirmation_gated() -> None:
    table = Base.metadata.tables["commitment_records"]
    names = {constraint.name for constraint in table.constraints if constraint.name}
    pending_index = next(
        index for index in table.indexes if index.name == "uq_commitment_records_pending_actor"
    )

    assert "ck_commitment_status" in names
    assert pending_index.unique is True
    assert pending_index.dialect_options["postgresql"].get("where") is not None


# --------------------------------------------------------------------- 向量


def test_embeddings_model_revision_in_unique_constraint() -> None:
    """模型版本参与唯一约束，新旧向量才能共存以支持双索引迁移。"""
    from sqlalchemy import UniqueConstraint

    table = Base.metadata.tables["embeddings"]
    constraint = next(
        c
        for c in table.constraints
        if isinstance(c, UniqueConstraint) and c.name == "uq_embeddings_object"
    )

    assert "model_revision" in [column.name for column in constraint.columns]


def test_embeddings_dimension_is_fixed() -> None:
    from nexus.modules.knowledge.infrastructure.models import EMBEDDING_DIM

    column = Base.metadata.tables["embeddings"].c.embedding

    assert column.type.dim == EMBEDDING_DIM  # type: ignore[attr-defined]


# --------------------------------------------------------------------- 身份


def test_channel_identity_external_key_is_unique() -> None:
    table = Base.metadata.tables["channel_identities"]
    names = {constraint.name for constraint in table.constraints if constraint.name}

    assert "uq_channel_identities_external" in names


def test_person_merge_is_soft() -> None:
    """合并用 merged_into 而非删除，保证可撤销。"""
    table = Base.metadata.tables["persons"]

    assert "merged_into" in table.c


# --------------------------------------------------------------------- 审计


def test_audit_log_has_no_update_path_by_design() -> None:
    """审计表结构上只有追加所需字段，没有 updated_at 之类的可变标记。"""
    table = Base.metadata.tables["audit_log"]
    names = {column.name for column in table.columns}

    assert "occurred_at" in names
    assert "updated_at" not in names
    assert "deleted_at" not in names
