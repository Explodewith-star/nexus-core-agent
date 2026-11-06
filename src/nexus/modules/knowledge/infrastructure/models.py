"""knowledge 模块的持久化模型。

三处关键设计：

* ``fact_records`` 用**部分唯一索引**强制"同一 (subject, predicate) 至多一条 active"；
* ``memory_candidates.validation_reasons`` 用 ``TEXT[]``，因为需要 ``= ANY(...)`` 查询；
* ``embeddings.model_revision`` 参与唯一约束，使新旧向量可共存、可对比。
"""

from __future__ import annotations

from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from nexus.shared.infra.db import Base

#: bge-m3 的向量维度。HNSW 索引要求固定维度，换模型需新列或新表。
EMBEDDING_DIM = 1024


class FactRecordRow(Base):
    """事实版本链。旧事实不物理覆盖，通过 ``superseded_by_id`` 链接。"""

    __tablename__ = "fact_records"

    fact_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    workspace_id: Mapped[str | None] = mapped_column(Text)
    subject_identity_id: Mapped[str] = mapped_column(
        Text, ForeignKey("channel_identities.identity_id", ondelete="CASCADE"), nullable=False
    )
    predicate: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, server_default=text("1.0"))
    sensitivity: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'internal'")
    )
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    supersedes_id: Mapped[str | None] = mapped_column(
        Text,
        ForeignKey(
            "fact_records.fact_id",
            ondelete="SET NULL",
            deferrable=True,
            initially="DEFERRED",
        ),
    )
    superseded_by_id: Mapped[str | None] = mapped_column(
        Text,
        ForeignKey(
            "fact_records.fact_id",
            ondelete="SET NULL",
            deferrable=True,
            initially="DEFERRED",
        ),
    )
    source_candidate_id: Mapped[str] = mapped_column(Text, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="ck_fact_confidence"),
        CheckConstraint("valid_to IS NULL OR valid_to > valid_from", name="ck_fact_valid_range"),
        CheckConstraint(
            "status <> 'active' OR valid_to IS NULL", name="ck_fact_active_no_valid_to"
        ),
        CheckConstraint(
            "status <> 'superseded' OR (valid_to IS NOT NULL AND superseded_by_id IS NOT NULL)",
            name="ck_fact_superseded_complete",
        ),
        # 部分唯一索引：同一 (tenant, subject, predicate) 至多一条 active
        Index(
            "uq_fact_records_active",
            "tenant_id",
            "subject_identity_id",
            "predicate",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index("ix_fact_records_subject", "tenant_id", "subject_identity_id"),
    )


class MemoryCandidateRow(Base):
    """记忆候选及其验证结果。"""

    __tablename__ = "memory_candidates"

    candidate_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    workspace_id: Mapped[str | None] = mapped_column(Text)
    subject_identity_id: Mapped[str] = mapped_column(Text, nullable=False)
    predicate: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    source_kind: Mapped[str] = mapped_column(Text, nullable=False)
    trust_level: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    stated_by_identity_id: Mapped[str | None] = mapped_column(Text)
    source_message_id: Mapped[str | None] = mapped_column(Text)
    source_ref: Mapped[str | None] = mapped_column(Text)
    text_snippet: Mapped[str | None] = mapped_column(Text)
    sensitivity: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'internal'")
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    validation_status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'pending'")
    )
    validation_reasons: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resulting_fact_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fact_records.fact_id", ondelete="SET NULL")
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("trust_level BETWEEN 0 AND 5", name="ck_candidate_trust"),
        Index(
            "ix_memory_candidates_pending",
            "tenant_id",
            "validation_status",
            postgresql_where=text("validation_status IN ('pending', 'needs_review')"),
        ),
    )


class MemorySourceInvalidationRow(Base):
    """Content-free replay fence for corrected or forgotten source messages."""

    __tablename__ = "memory_source_invalidations"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    source_message_id: Mapped[str] = mapped_column(Text, primary_key=True)
    subject_identity_id: Mapped[str] = mapped_column(Text, nullable=False)
    correction_message_id: Mapped[str | None] = mapped_column(Text)
    reason_code: Mapped[str] = mapped_column(Text, nullable=False)
    invalidated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "reason_code IN ('corrected', 'forgotten')",
            name="ck_memory_source_invalidation_reason",
        ),
        Index(
            "ix_memory_source_invalidation_subject",
            "tenant_id",
            "subject_identity_id",
        ),
    )


class CommitmentRow(Base):
    """User-confirmed commitment notes, private to their source conversation."""

    __tablename__ = "commitment_records"

    commitment_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    workspace_id: Mapped[str | None] = mapped_column(Text)
    conversation_id: Mapped[str] = mapped_column(Text, nullable=False)
    created_by_identity_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("channel_identities.identity_id", ondelete="CASCADE"),
        nullable=False,
    )
    created_by_channel_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    debtor_channel_user_id: Mapped[str | None] = mapped_column(Text)
    debtor_label: Mapped[str] = mapped_column(Text, nullable=False)
    creditor_channel_user_id: Mapped[str | None] = mapped_column(Text)
    creditor_label: Mapped[str] = mapped_column(Text, nullable=False)
    obligation: Mapped[str] = mapped_column(Text, nullable=False)
    source_message_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_quote: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completion_message_id: Mapped[str | None] = mapped_column(Text)
    completion_quote: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('awaiting_confirmation', 'open', 'completed', 'cancelled')",
            name="ck_commitment_status",
        ),
        CheckConstraint("length(obligation) BETWEEN 1 AND 100", name="ck_commitment_obligation"),
        Index(
            "ix_commitment_records_scope_status",
            "tenant_id",
            "conversation_id",
            "status",
        ),
        Index(
            "uq_commitment_records_pending_actor",
            "tenant_id",
            "conversation_id",
            "created_by_channel_user_id",
            unique=True,
            postgresql_where=text("status = 'awaiting_confirmation'"),
        ),
    )


class ForgetRequestRow(Base):
    """遗忘请求与执行状态。

    **本表不可删**：用户要求遗忘的是他的数据，"我们收到并执行了遗忘"
    这一事实必须留痕，否则无法自证合规。
    """

    __tablename__ = "forget_requests"

    request_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    subject_identity_id: Mapped[str] = mapped_column(Text, nullable=False)
    predicates: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    targets: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    requested_by: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    completed_targets: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_forget_requests_pending", "status"),)


class EmbeddingRow(Base):
    """向量索引。模型版本参与唯一约束，使新旧向量共存并可对比。"""

    __tablename__ = "embeddings"

    embedding_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    object_type: Mapped[str] = mapped_column(Text, nullable=False)
    object_id: Mapped[str] = mapped_column(Text, nullable=False)
    model_id: Mapped[str] = mapped_column(Text, nullable=False)
    model_revision: Mapped[str] = mapped_column(Text, nullable=False)
    dimension: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIM), nullable=False)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "object_type",
            "object_id",
            "model_id",
            "model_revision",
            name="uq_embeddings_object",
        ),
        CheckConstraint(f"dimension = {EMBEDDING_DIM}", name="ck_embeddings_dimension"),
        Index(
            "ix_embeddings_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )
