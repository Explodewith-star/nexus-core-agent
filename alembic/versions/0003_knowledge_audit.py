"""knowledge 表 + 审计日志（含防篡改）

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

EMBEDDING_DIM = 1024


def upgrade() -> None:
    # pgvector：HNSW 索引依赖扩展
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "fact_records",
        sa.Column("fact_id", sa.Text(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("workspace_id", sa.Text(), nullable=True),
        sa.Column(
            "subject_identity_id",
            sa.Text(),
            sa.ForeignKey("channel_identities.identity_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("predicate", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False, server_default=sa.text("1.0")),
        sa.Column("sensitivity", sa.Text(), nullable=False, server_default=sa.text("'internal'")),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_to", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "supersedes_id",
            sa.Text(),
            sa.ForeignKey(
                "fact_records.fact_id",
                ondelete="SET NULL",
                deferrable=True,
                initially="DEFERRED",
            ),
            nullable=True,
        ),
        sa.Column(
            "superseded_by_id",
            sa.Text(),
            sa.ForeignKey(
                "fact_records.fact_id",
                ondelete="SET NULL",
                deferrable=True,
                initially="DEFERRED",
            ),
            nullable=True,
        ),
        sa.Column("source_candidate_id", sa.Text(), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("confidence >= 0 AND confidence <= 1", name="ck_fact_confidence"),
        sa.CheckConstraint("valid_to IS NULL OR valid_to > valid_from", name="ck_fact_valid_range"),
        sa.CheckConstraint(
            "status <> 'active' OR valid_to IS NULL", name="ck_fact_active_no_valid_to"
        ),
        sa.CheckConstraint(
            "status <> 'superseded' OR (valid_to IS NOT NULL AND superseded_by_id IS NOT NULL)",
            name="ck_fact_superseded_complete",
        ),
    )
    # 部分唯一索引：同一 (tenant, subject, predicate) 至多一条 active
    op.execute(
        """
        CREATE UNIQUE INDEX uq_fact_records_active
            ON fact_records (tenant_id, subject_identity_id, predicate)
            WHERE status = 'active'
        """
    )
    op.create_index("ix_fact_records_subject", "fact_records", ["tenant_id", "subject_identity_id"])

    op.create_table(
        "memory_candidates",
        sa.Column("candidate_id", sa.Text(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("workspace_id", sa.Text(), nullable=True),
        sa.Column("subject_identity_id", sa.Text(), nullable=False),
        sa.Column("predicate", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("source_kind", sa.Text(), nullable=False),
        sa.Column("trust_level", sa.SmallInteger(), nullable=False),
        sa.Column("stated_by_identity_id", sa.Text(), nullable=True),
        sa.Column("source_ref", sa.Text(), nullable=True),
        sa.Column("text_snippet", sa.Text(), nullable=True),
        sa.Column("sensitivity", sa.Text(), nullable=False, server_default=sa.text("'internal'")),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "validation_status", sa.Text(), nullable=False, server_default=sa.text("'pending'")
        ),
        sa.Column(
            "validation_reasons",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column("validated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "resulting_fact_id",
            sa.Text(),
            sa.ForeignKey("fact_records.fact_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("trust_level BETWEEN 0 AND 5", name="ck_candidate_trust"),
    )
    op.execute(
        """
        CREATE INDEX ix_memory_candidates_pending
            ON memory_candidates (tenant_id, validation_status)
            WHERE validation_status IN ('pending', 'needs_review')
        """
    )

    op.create_table(
        "forget_requests",
        sa.Column("request_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("subject_identity_id", sa.Text(), nullable=False),
        sa.Column(
            "predicates",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column("targets", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("requested_by", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column(
            "completed_targets",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_forget_requests_pending", "forget_requests", ["status"])

    op.create_table(
        "embeddings",
        sa.Column("embedding_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("object_type", sa.Text(), nullable=False),
        sa.Column("object_id", sa.Text(), nullable=False),
        sa.Column("model_id", sa.Text(), nullable=False),
        sa.Column("model_revision", sa.Text(), nullable=False),
        sa.Column("dimension", sa.SmallInteger(), nullable=False),
        sa.Column("embedding", Vector(EMBEDDING_DIM), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "object_type",
            "object_id",
            "model_id",
            "model_revision",
            name="uq_embeddings_object",
        ),
        sa.CheckConstraint(f"dimension = {EMBEDDING_DIM}", name="ck_embeddings_dimension"),
    )
    # HNSW 索引必须用原生 SQL（ORM Index 无法表达向量算子类）
    op.execute(
        """
        CREATE INDEX ix_embeddings_hnsw ON embeddings
            USING hnsw (embedding vector_cosine_ops)
            WITH (m = 16, ef_construction = 64)
        """
    )

    op.create_table(
        "audit_log",
        sa.Column("audit_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("actor_type", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=True),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("target_type", sa.Text(), nullable=True),
        sa.Column("target_id", sa.Text(), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("reason_code", sa.Text(), nullable=True),
        sa.Column("trace_id", sa.Text(), nullable=True),
        sa.Column(
            "detail",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index("ix_audit_log_tenant_time", "audit_log", ["tenant_id", "occurred_at"])
    op.create_index("ix_audit_log_trace", "audit_log", ["trace_id"])

    # 审计表只追加：撤销应用账号的 UPDATE/DELETE 权限。
    # 若账号是超级用户或表所有者，REVOKE 不会生效——此处尽力而为，
    # 真正的强制需要独立的写入角色（记录在数据库设计文档的待确认事项中）。
    op.execute(
        """
        DO $$
        DECLARE
            app_role TEXT := current_user;
        BEGIN
            EXECUTE format('REVOKE UPDATE, DELETE ON audit_log FROM %I', app_role);
        EXCEPTION WHEN OTHERS THEN
            RAISE NOTICE 'REVOKE audit_log 失败（可能是表所有者）：%', SQLERRM;
        END $$;
        """
    )


def downgrade() -> None:
    op.drop_index("ix_audit_log_trace", table_name="audit_log")
    op.drop_index("ix_audit_log_tenant_time", table_name="audit_log")
    op.drop_table("audit_log")

    op.execute("DROP INDEX IF EXISTS ix_embeddings_hnsw")
    op.drop_table("embeddings")
    op.drop_index("ix_forget_requests_pending", table_name="forget_requests")
    op.drop_table("forget_requests")
    op.execute("DROP INDEX IF EXISTS ix_memory_candidates_pending")
    op.drop_table("memory_candidates")
    op.drop_index("ix_fact_records_subject", table_name="fact_records")
    op.execute("DROP INDEX IF EXISTS uq_fact_records_active")
    op.drop_table("fact_records")
    # 不 DROP EXTENSION vector：可能被其他 schema 使用
