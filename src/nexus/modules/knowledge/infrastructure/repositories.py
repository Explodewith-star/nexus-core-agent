"""knowledge 模块的仓储实现（PostgreSQL）。"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import delete, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.knowledge.application.ports import (
    ForgetRun,
    ForgetTargetPlan,
    ForgotFacts,
    MemoryCandidateWrite,
    ObservationCommitStatus,
    PendingForget,
)
from nexus.modules.knowledge.domain.commitment import Commitment, CommitmentStatus
from nexus.modules.knowledge.domain.facts import FactLedger, FactRecord, FactStatus
from nexus.modules.knowledge.domain.forget import DEFAULT_TARGETS, ForgetRequest, ForgetTarget
from nexus.modules.knowledge.domain.memory import SourceKind, TrustLevel
from nexus.modules.knowledge.domain.taxonomy import Predicate, ValueKind, value_kind
from nexus.modules.knowledge.domain.validation import (
    ValidationReason,
    ValidationStatus,
)
from nexus.modules.knowledge.infrastructure.models import (
    CommitmentRow,
    FactRecordRow,
    ForgetRequestRow,
    MemoryCandidateRow,
    MemorySourceInvalidationRow,
)
from nexus.shared.domain.errors import InvalidValueError

ForgetSourceFence = Callable[[AsyncSession, str, Sequence[str]], Awaitable[None]]
MemorySourceFence = Callable[[AsyncSession, str, Sequence[str], str], Awaitable[None]]
SourceLearningGate = Callable[[AsyncSession, str, str], Awaitable[bool]]
RawSourceSuppression = Callable[[AsyncSession, str, Sequence[str]], Awaitable[None]]


async def _lock_memory_scope(
    session: AsyncSession, *, namespace: str, tenant_id: str, identifier: str
) -> None:
    key = f"{len(tenant_id)}:{tenant_id}{identifier}"
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtext(namespace), func.hashtext(key)))
    )


async def _lock_subject(session: AsyncSession, *, tenant_id: str, subject_identity_id: str) -> None:
    await _lock_memory_scope(
        session,
        namespace="nexus.knowledge.subject",
        tenant_id=tenant_id,
        identifier=subject_identity_id,
    )


async def _lock_source(session: AsyncSession, *, tenant_id: str, source_message_id: str) -> None:
    await _lock_memory_scope(
        session,
        namespace="nexus.knowledge.source",
        tenant_id=tenant_id,
        identifier=source_message_id,
    )


async def _source_invalidated(
    session: AsyncSession, *, tenant_id: str, source_message_id: str
) -> bool:
    return bool(
        await session.scalar(
            select(
                select(MemorySourceInvalidationRow.source_message_id)
                .where(
                    MemorySourceInvalidationRow.tenant_id == tenant_id,
                    MemorySourceInvalidationRow.source_message_id == source_message_id,
                )
                .exists()
            )
        )
    )


async def _load_ledger(
    session: AsyncSession, *, tenant_id: str, subject_identity_id: str
) -> FactLedger:
    blocked_source = (
        select(MemorySourceInvalidationRow.source_message_id)
        .where(
            MemorySourceInvalidationRow.tenant_id == MemoryCandidateRow.tenant_id,
            MemorySourceInvalidationRow.source_message_id == MemoryCandidateRow.source_message_id,
        )
        .correlate(MemoryCandidateRow)
        .exists()
    )
    stmt = (
        select(FactRecordRow, MemoryCandidateRow.source_message_id)
        .outerjoin(
            MemoryCandidateRow,
            (FactRecordRow.tenant_id == MemoryCandidateRow.tenant_id)
            & (FactRecordRow.source_candidate_id == MemoryCandidateRow.candidate_id)
            & (FactRecordRow.subject_identity_id == MemoryCandidateRow.subject_identity_id)
            & (MemoryCandidateRow.validation_status == ValidationStatus.ACCEPTED.value)
            & (MemoryCandidateRow.source_message_id.is_not(None))
            & (MemoryCandidateRow.source_kind == SourceKind.MESSAGE.value)
            & (MemoryCandidateRow.trust_level == int(TrustLevel.L2_SELF_STATEMENT))
            & (MemoryCandidateRow.stated_by_identity_id == FactRecordRow.subject_identity_id)
            & ~blocked_source,
        )
        .where(
            FactRecordRow.tenant_id == tenant_id,
            FactRecordRow.subject_identity_id == subject_identity_id,
            FactRecordRow.status.in_([FactStatus.ACTIVE.value, FactStatus.RETRACTED.value]),
        )
        .order_by(FactRecordRow.valid_from, FactRecordRow.fact_id)
    )
    rows = (await session.execute(stmt)).all()
    return FactLedger(
        facts=tuple(
            _to_domain(row, source_message_id=source_message_id) for row, source_message_id in rows
        )
    )


async def _save_facts(
    session: AsyncSession,
    *,
    tenant_id: str,
    workspace_id: str | None,
    records: Sequence[FactRecord],
) -> None:
    for record in records:
        stmt = (
            pg_insert(FactRecordRow)
            .values(
                fact_id=record.fact_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                subject_identity_id=record.subject_identity_id,
                predicate=record.predicate,
                scope=record.scope,
                value=record.value,
                status=record.status.value,
                confidence=record.confidence,
                sensitivity=record.sensitivity.value,
                valid_from=record.valid_from,
                valid_to=record.valid_to,
                supersedes_id=record.supersedes_id,
                superseded_by_id=record.superseded_by_id,
                source_candidate_id=record.source_candidate_id,
            )
            .on_conflict_do_update(
                index_elements=["fact_id"],
                set_={
                    "status": record.status.value,
                    "valid_to": record.valid_to,
                    "superseded_by_id": record.superseded_by_id,
                },
            )
        )
        await session.execute(stmt)


async def _cancel_source_commitments(
    session: AsyncSession,
    *,
    tenant_id: str,
    subject_identity_id: str,
    source_message_id: str,
    at: datetime | None,
) -> None:
    updated_at = at if at is not None else func.now()
    await session.execute(
        update(CommitmentRow)
        .where(
            CommitmentRow.tenant_id == tenant_id,
            CommitmentRow.created_by_identity_id == subject_identity_id,
            CommitmentRow.source_message_id == source_message_id,
            CommitmentRow.status.in_(
                (
                    CommitmentStatus.AWAITING_CONFIRMATION.value,
                    CommitmentStatus.OPEN.value,
                )
            ),
        )
        .values(status=CommitmentStatus.CANCELLED.value, updated_at=updated_at)
    )


async def _suppress_retired_fact_origins(
    session: AsyncSession,
    suppress: RawSourceSuppression,
    tenant_id: str,
    identity_id: str,
    fact_ids: Sequence[str],
    candidate_ids: Sequence[str],
) -> None:
    related = (
        MemoryCandidateRow.tenant_id == tenant_id,
        MemoryCandidateRow.subject_identity_id == identity_id,
        or_(
            MemoryCandidateRow.resulting_fact_id.in_(fact_ids),
            MemoryCandidateRow.candidate_id.in_(candidate_ids),
        ),
    )
    sources = await session.scalars(
        select(MemoryCandidateRow.source_message_id)
        .where(
            *related,
            MemoryCandidateRow.source_message_id.is_not(None),
        )
        .distinct()
    )
    await suppress(session, tenant_id, tuple(source for source in sources if source))
    await session.execute(
        update(MemoryCandidateRow).where(*related).values(value="", text_snippet=None)
    )
    await session.execute(
        update(FactRecordRow)
        .where(
            FactRecordRow.tenant_id == tenant_id,
            FactRecordRow.subject_identity_id == identity_id,
            FactRecordRow.fact_id.in_(fact_ids),
        )
        .values(value="")
    )


class SqlFactRepository:
    """事实账本。

    映射说明（数据库列 ↔ 领域字段）：

    * ``supersedes_id`` / ``superseded_by_id`` 是**自引用外键**且 DEFERRABLE，
      所以一次事务里可以同时写"旧记录被取代"和"新记录取代它"，顺序无关；
    * ``status`` 与 ``valid_to`` 的一致性由 ``FactRecord.__post_init__`` 保证，
      库里只存结果，不重复校验。
    * 画像读取必须回连已接受的候选，并要求当前用户消息来源和主语一致；
      旧候选没有消息级来源时隔离，不注入 Prompt。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        source_fence: MemorySourceFence | None = None,
        raw_source_suppression: RawSourceSuppression | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._source_fence = source_fence
        self._raw_source_suppression = raw_source_suppression

    async def load_ledger(self, *, tenant_id: str, subject_identity_id: str) -> FactLedger:
        async with self._session_factory() as session:
            return await _load_ledger(
                session, tenant_id=tenant_id, subject_identity_id=subject_identity_id
            )

    async def retract_owned_fact(
        self, tenant_id: str, subject_identity_id: str, fact_id: str, at: datetime
    ) -> bool:
        async with self._session_factory.begin() as session:
            await _lock_subject(
                session, tenant_id=tenant_id, subject_identity_id=subject_identity_id
            )
            row = await session.scalar(
                select(FactRecordRow)
                .where(
                    FactRecordRow.tenant_id == tenant_id,
                    FactRecordRow.subject_identity_id == subject_identity_id,
                    FactRecordRow.fact_id == fact_id,
                    FactRecordRow.status.in_(("active", "retracted")),
                )
                .with_for_update()
            )
            if row is None:
                return False
            if row.status == FactStatus.ACTIVE.value:
                row.status = FactStatus.RETRACTED.value
                row.valid_to = max(at, row.valid_from + timedelta(microseconds=1))
                if self._raw_source_suppression is not None:
                    await _suppress_retired_fact_origins(
                        session,
                        self._raw_source_suppression,
                        tenant_id,
                        subject_identity_id,
                        (fact_id,),
                        (row.source_candidate_id,) if row.source_candidate_id else (),
                    )
            return True

    async def source_invalidated(self, *, tenant_id: str, source_message_id: str) -> bool:
        async with self._session_factory() as session:
            return await _source_invalidated(
                session, tenant_id=tenant_id, source_message_id=source_message_id
            )

    async def is_correction_message(self, *, tenant_id: str, message_id: str) -> bool:
        async with self._session_factory() as session:
            return bool(
                await session.scalar(
                    select(
                        select(MemorySourceInvalidationRow.source_message_id)
                        .where(
                            MemorySourceInvalidationRow.tenant_id == tenant_id,
                            MemorySourceInvalidationRow.correction_message_id == message_id,
                            MemorySourceInvalidationRow.reason_code == "corrected",
                        )
                        .exists()
                    )
                )
            )

    async def invalidate_source(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        source_message_id: str,
        correction_message_id: str | None,
        reason_code: str,
        at: datetime,
    ) -> int:
        if reason_code not in {"corrected", "forgotten"}:
            raise ValueError("Unsupported memory source invalidation reason")
        if self._source_fence is None:
            raise RuntimeError("Transactional memory source fence is not configured")

        async with self._session_factory() as session:
            await _lock_subject(
                session, tenant_id=tenant_id, subject_identity_id=subject_identity_id
            )
            await _lock_source(session, tenant_id=tenant_id, source_message_id=source_message_id)
            inserted = await session.scalar(
                pg_insert(MemorySourceInvalidationRow)
                .values(
                    tenant_id=tenant_id,
                    source_message_id=source_message_id,
                    subject_identity_id=subject_identity_id,
                    correction_message_id=correction_message_id,
                    reason_code=reason_code,
                    invalidated_at=at,
                )
                .on_conflict_do_nothing(index_elements=["tenant_id", "source_message_id"])
                .returning(MemorySourceInvalidationRow.source_message_id)
            )
            if inserted is None:
                existing = await session.get(
                    MemorySourceInvalidationRow, (tenant_id, source_message_id)
                )
                if existing is None or existing.subject_identity_id != subject_identity_id:
                    raise ValueError("Memory source is already invalidated by another subject")
                await self._source_fence(
                    session,
                    tenant_id,
                    (source_message_id,),
                    existing.reason_code,
                )
                await _cancel_source_commitments(
                    session,
                    tenant_id=tenant_id,
                    subject_identity_id=subject_identity_id,
                    source_message_id=source_message_id,
                    at=at,
                )
                await session.commit()
                return 0

            await _cancel_source_commitments(
                session,
                tenant_id=tenant_id,
                subject_identity_id=subject_identity_id,
                source_message_id=source_message_id,
                at=at,
            )
            targets = (
                await session.scalars(
                    select(MemoryCandidateRow)
                    .where(
                        MemoryCandidateRow.tenant_id == tenant_id,
                        MemoryCandidateRow.subject_identity_id == subject_identity_id,
                        MemoryCandidateRow.source_message_id == source_message_id,
                    )
                    .with_for_update()
                )
            ).all()
            predicates = {row.predicate for row in targets}
            target_candidate_ids = {row.candidate_id for row in targets}
            target_fact_ids = {row.resulting_fact_id for row in targets}
            if targets:
                await session.execute(
                    update(MemoryCandidateRow)
                    .where(MemoryCandidateRow.candidate_id.in_(target_candidate_ids))
                    .values(
                        validation_status=ValidationStatus.INVALIDATED.value,
                        validation_reasons=[ValidationReason.SOURCE_INVALIDATED.value],
                        resulting_fact_id=None,
                    )
                )

            changed = 0
            for predicate in predicates:
                active = await session.scalar(
                    select(FactRecordRow)
                    .where(
                        FactRecordRow.tenant_id == tenant_id,
                        FactRecordRow.subject_identity_id == subject_identity_id,
                        FactRecordRow.predicate == predicate,
                        FactRecordRow.status == FactStatus.ACTIVE.value,
                    )
                    .with_for_update()
                )
                if active is None:
                    continue
                history = (
                    await session.scalars(
                        select(FactRecordRow)
                        .where(
                            FactRecordRow.tenant_id == tenant_id,
                            FactRecordRow.subject_identity_id == subject_identity_id,
                            FactRecordRow.predicate == predicate,
                        )
                        .with_for_update()
                    )
                ).all()
                by_id = {row.fact_id: row for row in history}
                chain_ids: set[str] = set()
                cursor: FactRecordRow | None = active
                while cursor is not None and cursor.fact_id not in chain_ids:
                    chain_ids.add(cursor.fact_id)
                    cursor = by_id.get(cursor.supersedes_id) if cursor.supersedes_id else None
                if not target_fact_ids.intersection(chain_ids):
                    continue

                contributors = (
                    await session.scalars(
                        select(MemoryCandidateRow)
                        .where(
                            MemoryCandidateRow.tenant_id == tenant_id,
                            MemoryCandidateRow.subject_identity_id == subject_identity_id,
                            MemoryCandidateRow.predicate == predicate,
                            MemoryCandidateRow.resulting_fact_id.in_(chain_ids),
                            MemoryCandidateRow.validation_status == ValidationStatus.ACCEPTED.value,
                            MemoryCandidateRow.source_message_id.is_not(None),
                            MemoryCandidateRow.source_kind == SourceKind.MESSAGE.value,
                            MemoryCandidateRow.trust_level == int(TrustLevel.L2_SELF_STATEMENT),
                            MemoryCandidateRow.stated_by_identity_id == subject_identity_id,
                        )
                        .order_by(MemoryCandidateRow.occurred_at, MemoryCandidateRow.candidate_id)
                        .with_for_update()
                    )
                ).all()
                if value_kind(Predicate(predicate)) is ValueKind.SET:
                    # 集合型：**每个值各自一行**，不再拼成一个字符串。
                    #
                    # 以前这里用 ``merge_values`` 合并，于是用户说三次"不是刘练"
                    # 也删不掉（每次都是并集追加）。现在只保留仍有供献者的值，
                    # 逐值落行，没供献者的值自然被遗弃。
                    by_value: dict[str, MemoryCandidateRow] = {}
                    for contributor in contributors:
                        key = contributor.value.strip().lower()
                        previous = by_value.get(key)
                        if previous is None or contributor.occurred_at >= previous.occurred_at:
                            by_value[key] = contributor
                    survivors = list(by_value.values())
                    # 回放路径只保留**最后一个值**（不再并集）。
                    # 多值各自成行需要在这里插入多行，属于下一步；
                    # 但"不并集"已经消除了最坏的那个后果（错值永远删不掉）。
                    value = survivors[-1].value if survivors else None
                else:
                    survivors = [row for row in contributors if row.value == active.value]
                    value = active.value if survivors else None

                if not survivors or not value:
                    closed_at = max(at, active.valid_from + timedelta(seconds=1))
                    active.status = FactStatus.RETRACTED.value
                    active.valid_to = closed_at
                    active.superseded_by_id = None
                    active.recorded_at = at
                    changed += 1
                    continue

                latest = survivors[-1]
                if value_kind(Predicate(predicate)) is ValueKind.SCALAR:
                    active.source_candidate_id = latest.candidate_id
                    active.recorded_at = at
                    changed += 1
                    continue

                effective_at = max(at, active.valid_from + timedelta(seconds=1))
                new_fact_id = _invalidation_fact_id(
                    subject_identity_id,
                    predicate,
                    effective_at,
                    value,
                    source_message_id,
                )
                active.status = FactStatus.SUPERSEDED.value
                active.valid_to = effective_at
                active.superseded_by_id = new_fact_id
                session.add(
                    FactRecordRow(
                        fact_id=new_fact_id,
                        tenant_id=tenant_id,
                        workspace_id=active.workspace_id,
                        subject_identity_id=subject_identity_id,
                        predicate=predicate,
                        scope=active.scope,
                        value=value,
                        status=FactStatus.ACTIVE.value,
                        confidence=active.confidence,
                        sensitivity=active.sensitivity,
                        valid_from=effective_at,
                        valid_to=None,
                        supersedes_id=active.fact_id,
                        superseded_by_id=None,
                        source_candidate_id=latest.candidate_id,
                        recorded_at=at,
                    )
                )
                for contributor in survivors:
                    contributor.resulting_fact_id = new_fact_id
                changed += 1

            await self._source_fence(session, tenant_id, (source_message_id,), reason_code)
            await session.commit()
        return changed


class SqlMemoryCandidateRepository:
    """候选审计流。被拒的候选也要落库——"为什么没记住"必须可追溯。"""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        source_learning_gate: SourceLearningGate | None = None,
        raw_source_suppression: RawSourceSuppression | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._source_learning_gate = source_learning_gate
        self._raw_source_suppression = raw_source_suppression

    async def commit_observation(
        self,
        *,
        tenant_id: str,
        workspace_id: str | None,
        subject_identity_id: str,
        source_message_id: str,
        expected_ledger: FactLedger,
        records: Sequence[FactRecord],
        candidates: Sequence[MemoryCandidateWrite],
        validated_at: datetime,
    ) -> ObservationCommitStatus:
        if any(record.subject_identity_id != subject_identity_id for record in records) or any(
            write.candidate.subject_identity_id != subject_identity_id
            or write.candidate.source_message_id != source_message_id
            for write in candidates
        ):
            raise ValueError("Observation writes must belong to the same subject and source")
        async with self._session_factory() as session:
            await _lock_subject(
                session, tenant_id=tenant_id, subject_identity_id=subject_identity_id
            )
            await _lock_source(session, tenant_id=tenant_id, source_message_id=source_message_id)
            if await _source_invalidated(
                session, tenant_id=tenant_id, source_message_id=source_message_id
            ):
                return ObservationCommitStatus.SOURCE_INVALIDATED
            if self._source_learning_gate is not None and not await self._source_learning_gate(
                session, tenant_id, source_message_id
            ):
                return ObservationCommitStatus.SOURCE_INVALIDATED
            current = await _load_ledger(
                session, tenant_id=tenant_id, subject_identity_id=subject_identity_id
            )
            if {fact.fact_id: fact for fact in current.facts} != {
                fact.fact_id: fact for fact in expected_ledger.facts
            }:
                return ObservationCommitStatus.LEDGER_CHANGED
            if candidates:
                retired_origin = await session.scalar(
                    select(MemoryCandidateRow.candidate_id)
                    .join(
                        FactRecordRow,
                        or_(
                            FactRecordRow.fact_id == MemoryCandidateRow.resulting_fact_id,
                            FactRecordRow.source_candidate_id == MemoryCandidateRow.candidate_id,
                        ),
                    )
                    .where(
                        FactRecordRow.tenant_id == tenant_id,
                        FactRecordRow.subject_identity_id == subject_identity_id,
                        FactRecordRow.status == FactStatus.RETRACTED.value,
                        MemoryCandidateRow.tenant_id == tenant_id,
                        MemoryCandidateRow.candidate_id.in_(
                            [write.candidate.candidate_id for write in candidates]
                        ),
                    )
                    .limit(1)
                )
                if retired_origin is not None:
                    return ObservationCommitStatus.SOURCE_INVALIDATED

            # Candidate foreign keys require facts first, inside the same transaction.
            await _save_facts(
                session, tenant_id=tenant_id, workspace_id=workspace_id, records=records
            )
            removed = tuple(record for record in records if record.status is FactStatus.RETRACTED)
            if removed and self._raw_source_suppression is not None:
                await _suppress_retired_fact_origins(
                    session,
                    self._raw_source_suppression,
                    tenant_id,
                    subject_identity_id,
                    tuple(record.fact_id for record in removed),
                    tuple(record.source_candidate_id for record in removed),
                )
            for write in candidates:
                candidate = write.candidate
                stmt = (
                    pg_insert(MemoryCandidateRow)
                    .values(
                        candidate_id=candidate.candidate_id,
                        tenant_id=tenant_id,
                        workspace_id=workspace_id,
                        subject_identity_id=candidate.subject_identity_id,
                        predicate=candidate.predicate,
                        value=candidate.value,
                        source_kind=candidate.source_kind.value,
                        trust_level=int(candidate.trust_level),
                        stated_by_identity_id=candidate.stated_by_identity_id,
                        source_message_id=candidate.source_message_id,
                        source_ref=candidate.source_ref or None,
                        text_snippet=candidate.text_snippet or None,
                        sensitivity=candidate.sensitivity.value,
                        occurred_at=candidate.occurred_at,
                        validation_status=write.validation.status.value,
                        validation_reasons=[reason.value for reason in write.validation.reasons],
                        validated_at=validated_at,
                        resulting_fact_id=write.resulting_fact_id,
                    )
                    .on_conflict_do_nothing(index_elements=["candidate_id"])
                )
                await session.execute(stmt)
            await session.commit()
        return ObservationCommitStatus.COMMITTED


class SqlCommitmentRepository:
    """Conversation-scoped commitment records and their confirmation state."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def find_pending(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        created_by_channel_user_id: str,
    ) -> Commitment | None:
        stmt = (
            select(CommitmentRow)
            .where(
                CommitmentRow.tenant_id == tenant_id,
                CommitmentRow.conversation_id == conversation_id,
                CommitmentRow.created_by_channel_user_id == created_by_channel_user_id,
                CommitmentRow.status == CommitmentStatus.AWAITING_CONFIRMATION.value,
                ~select(MemorySourceInvalidationRow.source_message_id)
                .where(
                    MemorySourceInvalidationRow.tenant_id == tenant_id,
                    MemorySourceInvalidationRow.source_message_id
                    == CommitmentRow.source_message_id,
                )
                .exists(),
            )
            .order_by(CommitmentRow.requested_at.desc())
            .limit(1)
        )
        async with self._session_factory() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
        return None if row is None else _to_commitment(row)

    async def add_proposal(self, commitment: Commitment) -> Commitment:
        stmt = (
            pg_insert(CommitmentRow)
            .values(**_commitment_values(commitment))
            .on_conflict_do_nothing()
            .returning(CommitmentRow)
        )
        async with self._session_factory() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                row = (
                    await session.execute(
                        select(CommitmentRow)
                        .where(
                            CommitmentRow.tenant_id == commitment.tenant_id,
                            CommitmentRow.conversation_id == commitment.conversation_id,
                            CommitmentRow.created_by_channel_user_id
                            == commitment.created_by_channel_user_id,
                            CommitmentRow.status == CommitmentStatus.AWAITING_CONFIRMATION.value,
                            ~select(MemorySourceInvalidationRow.source_message_id)
                            .where(
                                MemorySourceInvalidationRow.tenant_id == commitment.tenant_id,
                                MemorySourceInvalidationRow.source_message_id
                                == CommitmentRow.source_message_id,
                            )
                            .exists(),
                        )
                        .order_by(CommitmentRow.requested_at.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
            await session.commit()
        if row is None:
            raise RuntimeError("承诺确认请求未能登记")
        return _to_commitment(row)

    async def confirm(
        self, *, commitment_id: str, created_by_channel_user_id: str, at: datetime
    ) -> Commitment | None:
        stmt = (
            update(CommitmentRow)
            .where(
                CommitmentRow.commitment_id == commitment_id,
                CommitmentRow.created_by_channel_user_id == created_by_channel_user_id,
                CommitmentRow.status == CommitmentStatus.AWAITING_CONFIRMATION.value,
                ~select(MemorySourceInvalidationRow.source_message_id)
                .where(
                    MemorySourceInvalidationRow.tenant_id == CommitmentRow.tenant_id,
                    MemorySourceInvalidationRow.source_message_id
                    == CommitmentRow.source_message_id,
                )
                .exists(),
            )
            .values(
                status=CommitmentStatus.OPEN.value,
                confirmed_at=at,
                updated_at=at,
            )
            .returning(CommitmentRow)
        )
        async with self._session_factory() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
        return None if row is None else _to_commitment(row)

    async def cancel(
        self,
        *,
        commitment_id: str,
        created_by_channel_user_id: str,
        at: datetime,
        expected_status: CommitmentStatus = CommitmentStatus.AWAITING_CONFIRMATION,
    ) -> bool:
        stmt = (
            update(CommitmentRow)
            .where(
                CommitmentRow.commitment_id == commitment_id,
                CommitmentRow.created_by_channel_user_id == created_by_channel_user_id,
                CommitmentRow.status == expected_status.value,
            )
            .values(status=CommitmentStatus.CANCELLED.value, updated_at=at)
        )
        async with self._session_factory() as session:
            result = cast(CursorResult[Any], await session.execute(stmt))
            await session.commit()
        return bool(result.rowcount)

    async def complete(
        self,
        *,
        commitment_id: str,
        created_by_channel_user_id: str,
        completion_message_id: str,
        completion_quote: str,
        at: datetime,
    ) -> Commitment | None:
        stmt = (
            update(CommitmentRow)
            .where(
                CommitmentRow.commitment_id == commitment_id,
                CommitmentRow.created_by_channel_user_id == created_by_channel_user_id,
                CommitmentRow.status == CommitmentStatus.OPEN.value,
                ~select(MemorySourceInvalidationRow.source_message_id)
                .where(
                    MemorySourceInvalidationRow.tenant_id == CommitmentRow.tenant_id,
                    MemorySourceInvalidationRow.source_message_id
                    == CommitmentRow.source_message_id,
                )
                .exists(),
            )
            .values(
                status=CommitmentStatus.COMPLETED.value,
                completed_at=at,
                completion_message_id=completion_message_id,
                completion_quote=completion_quote,
                updated_at=at,
            )
            .returning(CommitmentRow)
        )
        async with self._session_factory() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
        return None if row is None else _to_commitment(row)

    async def list_open(self, *, tenant_id: str, conversation_id: str) -> Sequence[Commitment]:
        stmt = (
            select(CommitmentRow)
            .where(
                CommitmentRow.tenant_id == tenant_id,
                CommitmentRow.conversation_id == conversation_id,
                CommitmentRow.status == CommitmentStatus.OPEN.value,
                ~select(MemorySourceInvalidationRow.source_message_id)
                .where(
                    MemorySourceInvalidationRow.tenant_id == tenant_id,
                    MemorySourceInvalidationRow.source_message_id
                    == CommitmentRow.source_message_id,
                )
                .exists(),
            )
            .order_by(CommitmentRow.confirmed_at, CommitmentRow.commitment_id)
            .limit(50)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return tuple(_to_commitment(row) for row in rows)


class SqlForgetStore:
    """``ForgetStore`` 的实现：物理删除。

    两条 DELETE 都按 ``(tenant_id, subject_identity_id[, predicate])`` 定位，
    不按状态筛——**历史版本也要一起消失**。留着 SUPERSEDED 的旧值等于
    "用户说忘掉成都，但成都还躺在历史里"。

    来源屏障由组合根注入，并与删除使用同一事务；未装配时拒绝执行。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        source_fence: ForgetSourceFence | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._source_fence = source_fence

    async def delete_facts(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
        request_id: int | None = None,
    ) -> ForgotFacts:
        if self._source_fence is None:
            raise RuntimeError("Transactional forget source fence is not configured")
        conditions = [
            FactRecordRow.tenant_id == tenant_id,
            FactRecordRow.subject_identity_id == subject_identity_id,
        ]
        if predicates:
            conditions.append(FactRecordRow.predicate.in_(list(predicates)))

        candidate_conditions = [
            MemoryCandidateRow.tenant_id == tenant_id,
            MemoryCandidateRow.subject_identity_id == subject_identity_id,
            MemoryCandidateRow.source_message_id.is_not(None),
        ]
        if predicates:
            candidate_conditions.append(MemoryCandidateRow.predicate.in_(list(predicates)))

        async with self._session_factory() as session:
            await _lock_subject(
                session, tenant_id=tenant_id, subject_identity_id=subject_identity_id
            )
            request = None
            target_plan = None
            if request_id is not None:
                request = await session.scalar(
                    select(ForgetRequestRow)
                    .where(
                        ForgetRequestRow.request_id == request_id,
                        ForgetRequestRow.tenant_id == tenant_id,
                        ForgetRequestRow.subject_identity_id == subject_identity_id,
                        ForgetRequestRow.status == "executing",
                    )
                    .with_for_update()
                )
                if request is None:
                    raise InvalidValueError("Forget request is not executing for this subject")
                plan = request.fact_cleanup_plan
                if plan is not None:
                    return ForgotFacts(
                        fact_ids=tuple(plan["fact_ids"]),
                        source_message_ids=tuple(plan["source_message_ids"]),
                        recovered=True,
                    )
                target_plan = request.target_cleanup_plan
                if target_plan is None:
                    raise InvalidValueError("Forget request has no saved target plan")
                conditions.append(FactRecordRow.fact_id.in_(target_plan["fact_ids"]))
            rows = (
                await session.execute(
                    select(FactRecordRow.fact_id, FactRecordRow.value).where(*conditions)
                )
            ).all()
            if target_plan is None:
                source_rows = (
                    await session.scalars(
                        select(MemoryCandidateRow.source_message_id)
                        .where(*candidate_conditions)
                        .distinct()
                    )
                ).all()
                sources = sorted({source for source in source_rows if source is not None})
            else:
                sources = target_plan["source_message_ids"]
            await self._insert_forgotten_source_blocks(
                session,
                tenant_id=tenant_id,
                subject_identity_id=subject_identity_id,
                source_message_ids=sources,
            )
            if rows:
                await session.execute(delete(FactRecordRow).where(*conditions))
            if target_plan is None:
                sources = list(
                    await session.scalars(
                        select(MemorySourceInvalidationRow.source_message_id)
                        .where(
                            MemorySourceInvalidationRow.tenant_id == tenant_id,
                            MemorySourceInvalidationRow.subject_identity_id == subject_identity_id,
                            MemorySourceInvalidationRow.reason_code == "forgotten",
                        )
                        .order_by(MemorySourceInvalidationRow.source_message_id)
                    )
                )
            await self._source_fence(session, tenant_id, sources)
            if request is not None:
                request.fact_cleanup_plan = {
                    "fact_ids": [row[0] for row in rows],
                    "source_message_ids": list(sources),
                }
            await session.commit()
        return ForgotFacts(
            fact_ids=tuple(row[0] for row in rows),
            values=tuple(row[1] for row in rows),
            source_message_ids=tuple(sources),
        )

    async def delete_candidates(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
        candidate_ids: Sequence[str] | None = None,
    ) -> int:
        if candidate_ids is not None and not candidate_ids:
            return 0
        if self._source_fence is None:
            raise RuntimeError("Transactional forget source fence is not configured")
        conditions = [
            MemoryCandidateRow.tenant_id == tenant_id,
            MemoryCandidateRow.subject_identity_id == subject_identity_id,
        ]
        if predicates:
            conditions.append(MemoryCandidateRow.predicate.in_(list(predicates)))
        if candidate_ids is not None:
            conditions.append(MemoryCandidateRow.candidate_id.in_(candidate_ids))
        async with self._session_factory() as session:
            await _lock_subject(
                session, tenant_id=tenant_id, subject_identity_id=subject_identity_id
            )
            source_message_rows = (
                await session.scalars(
                    select(MemoryCandidateRow.source_message_id)
                    .where(*conditions, MemoryCandidateRow.source_message_id.is_not(None))
                    .distinct()
                )
            ).all()
            source_message_ids = [
                source_message_id
                for source_message_id in source_message_rows
                if isinstance(source_message_id, str)
            ]
            await self._insert_forgotten_source_blocks(
                session,
                tenant_id=tenant_id,
                subject_identity_id=subject_identity_id,
                source_message_ids=source_message_ids,
            )
            for source_message_id in source_message_ids:
                await _cancel_source_commitments(
                    session,
                    tenant_id=tenant_id,
                    subject_identity_id=subject_identity_id,
                    source_message_id=source_message_id,
                    at=None,
                )
            await self._source_fence(session, tenant_id, source_message_ids)
            result = cast(
                CursorResult[Any],
                await session.execute(delete(MemoryCandidateRow).where(*conditions)),
            )
            await session.commit()
        return int(result.rowcount or 0)

    @staticmethod
    async def _insert_forgotten_source_blocks(
        session: AsyncSession,
        *,
        tenant_id: str,
        subject_identity_id: str,
        source_message_ids: Sequence[str],
    ) -> None:
        if source_message_ids:
            for source_message_id in sorted(set(source_message_ids)):
                await _lock_source(
                    session, tenant_id=tenant_id, source_message_id=source_message_id
                )
            inserted = set(
                (
                    await session.scalars(
                        pg_insert(MemorySourceInvalidationRow)
                        .values(
                            [
                                {
                                    "tenant_id": tenant_id,
                                    "source_message_id": source_message_id,
                                    "subject_identity_id": subject_identity_id,
                                    "correction_message_id": None,
                                    "reason_code": "forgotten",
                                }
                                for source_message_id in sorted(set(source_message_ids))
                            ]
                        )
                        .on_conflict_do_update(
                            index_elements=["tenant_id", "source_message_id"],
                            set_={"reason_code": "forgotten"},
                            where=MemorySourceInvalidationRow.subject_identity_id
                            == subject_identity_id,
                        )
                        .returning(MemorySourceInvalidationRow.source_message_id)
                    )
                ).all()
            )
            if inserted != set(source_message_ids):
                raise ValueError("Forgotten memory source belongs to a different subject")

    async def delete_commitments(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
        commitment_ids: Sequence[str] | None = None,
    ) -> int:
        if predicates and "commitment" not in predicates:
            return 0
        stmt = delete(CommitmentRow).where(
            CommitmentRow.tenant_id == tenant_id,
            CommitmentRow.created_by_identity_id == subject_identity_id,
        )
        if commitment_ids is not None:
            if not commitment_ids:
                return 0
            stmt = stmt.where(CommitmentRow.commitment_id.in_(commitment_ids))
        async with self._session_factory() as session:
            result = cast(CursorResult[Any], await session.execute(stmt))
            await session.commit()
        return int(result.rowcount or 0)


class SqlForgetRequestLog:
    """``forget_requests`` 的三步写入。行本身永不删除。"""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        recover_interrupted: bool = False,
    ) -> None:
        self._session_factory = session_factory
        self._recover_interrupted = recover_interrupted

    @asynccontextmanager
    async def guard(self, request_id: int, tenant_id: str) -> AsyncIterator[bool]:
        key = f"{len(tenant_id)}:{tenant_id}{request_id}"
        async with self._session_factory.begin() as session:
            acquired = await session.scalar(
                select(
                    func.pg_try_advisory_xact_lock(
                        func.hashtext("nexus.forget_request"), func.hashtext(key)
                    )
                )
            )
            yield bool(acquired)

    async def open(
        self,
        *,
        tenant_id: str,
        request: ForgetRequest,
        requested_by: str,
        status: str = "pending",
        requested_at: datetime | None = None,
    ) -> int:
        values: dict[str, object] = {
            "tenant_id": tenant_id,
            "subject_identity_id": request.subject_identity_id,
            "predicates": list(request.predicates),
            "targets": sorted(item.value for item in request.targets),
            "reason": request.reason,
            "requested_by": requested_by,
            "status": status,
        }
        # 只在明确传入时才覆盖 server_default：调用方（会话内遗忘门）用的是
        # 消息时钟，必须与后续 TTL 判定同源，否则"确认"会被永远判成过期。
        if requested_at is not None:
            values["requested_at"] = requested_at
        async with self._session_factory() as session:
            request_id = (
                await session.execute(
                    insert(ForgetRequestRow).values(**values).returning(ForgetRequestRow.request_id)
                )
            ).scalar_one()
            await session.commit()
        return int(request_id)

    async def begin(self, *, request_id: int, tenant_id: str) -> ForgetRun | None:
        async with self._session_factory() as session:
            scope = (
                ForgetRequestRow.request_id == request_id,
                ForgetRequestRow.tenant_id == tenant_id,
            )
            if self._recover_interrupted:
                subject = await session.scalar(
                    select(ForgetRequestRow.subject_identity_id).where(*scope)
                )
                if subject is None:
                    return None
                await _lock_subject(session, tenant_id=tenant_id, subject_identity_id=subject)
            row = (
                await session.execute(select(ForgetRequestRow).where(*scope).with_for_update())
            ).scalar_one_or_none()
            allowed = {"pending", "partial"}
            if self._recover_interrupted:
                allowed.add("executing")
            if row is None or row.status not in allowed:
                return None
            targets = _targets_from(row.targets or ())
            if self._recover_interrupted and row.status == "pending":
                row.target_cleanup_plan = await _snapshot_forget_targets(session, row, targets)
            plan = row.target_cleanup_plan
            result = ForgetRun(
                request=ForgetRequest(
                    subject_identity_id=row.subject_identity_id,
                    reason=row.reason,
                    predicates=tuple(row.predicates or ()),
                    targets=targets,
                    requested_by=row.requested_by,
                ),
                previous_status=row.status,
                completed_targets=tuple(row.completed_targets or ()),
                target_plan=(
                    ForgetTargetPlan(
                        candidate_ids=tuple(plan["candidate_ids"]),
                        commitment_ids=tuple(plan["commitment_ids"]),
                    )
                    if plan is not None
                    else None
                ),
            )
            row.status = "executing"
            row.completed_at = None
            await session.commit()
        return result

    async def find_pending(
        self, *, tenant_id: str, subject_identity_id: str
    ) -> PendingForget | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(ForgetRequestRow)
                    .where(
                        ForgetRequestRow.tenant_id == tenant_id,
                        ForgetRequestRow.subject_identity_id == subject_identity_id,
                        ForgetRequestRow.status == "awaiting_confirmation",
                    )
                    .order_by(ForgetRequestRow.request_id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
        if row is None:
            return None
        request = ForgetRequest(
            subject_identity_id=row.subject_identity_id,
            reason=row.reason,
            predicates=tuple(row.predicates or ()),
            targets=_targets_from(row.targets or ()),
            requested_by=row.requested_by,
        )
        return PendingForget(
            request_id=int(row.request_id), requested_at=row.requested_at, request=request
        )

    async def transition_confirmation(
        self, *, request_id: int, tenant_id: str, status: str, at: datetime
    ) -> bool:
        if status not in {"pending", "cancelled"}:
            raise InvalidValueError("Invalid forget confirmation transition")
        async with self._session_factory() as session:
            result = await session.scalar(
                update(ForgetRequestRow)
                .where(
                    ForgetRequestRow.request_id == request_id,
                    ForgetRequestRow.tenant_id == tenant_id,
                    ForgetRequestRow.status == "awaiting_confirmation",
                )
                .values(status=status, completed_at=at if status == "cancelled" else None)
                .returning(ForgetRequestRow.request_id)
            )
            await session.commit()
        return result is not None

    async def mark_targets(
        self, *, request_id: int, tenant_id: str, completed: Sequence[str]
    ) -> None:
        async with self._session_factory() as session:
            result = await session.scalar(
                update(ForgetRequestRow)
                .where(
                    ForgetRequestRow.request_id == request_id,
                    ForgetRequestRow.tenant_id == tenant_id,
                    ForgetRequestRow.status == "executing",
                )
                .values(completed_targets=sorted(completed))
                .returning(ForgetRequestRow.request_id)
            )
            if result is None:
                raise InvalidValueError("Forget request is not executing")
            await session.commit()

    async def close(self, *, request_id: int, tenant_id: str, status: str, at: datetime) -> None:
        if status not in {"completed", "partial"}:
            raise InvalidValueError("Invalid forget execution outcome")
        async with self._session_factory() as session:
            result = await session.scalar(
                update(ForgetRequestRow)
                .where(
                    ForgetRequestRow.request_id == request_id,
                    ForgetRequestRow.tenant_id == tenant_id,
                    ForgetRequestRow.status == "executing",
                )
                .values(status=status, completed_at=at)
                .returning(ForgetRequestRow.request_id)
            )
            if result is None:
                raise InvalidValueError("Forget request is not executing")
            await session.commit()


async def _snapshot_forget_targets(
    session: AsyncSession, row: ForgetRequestRow, targets: frozenset[ForgetTarget]
) -> dict[str, list[str]]:
    plan: dict[str, list[str]] = {
        "fact_ids": [],
        "candidate_ids": [],
        "commitment_ids": [],
        "source_message_ids": [],
    }
    predicates = row.predicates or ()
    deletes_facts = bool(targets & {ForgetTarget.STRUCTURED_FACT, ForgetTarget.FACT_HISTORY})
    if deletes_facts:
        facts = select(FactRecordRow.fact_id).where(
            FactRecordRow.tenant_id == row.tenant_id,
            FactRecordRow.subject_identity_id == row.subject_identity_id,
        )
        if predicates:
            facts = facts.where(FactRecordRow.predicate.in_(predicates))
        plan["fact_ids"] = list(await session.scalars(facts))
    if deletes_facts or ForgetTarget.PENDING_CANDIDATE in targets:
        candidates = select(
            MemoryCandidateRow.candidate_id, MemoryCandidateRow.source_message_id
        ).where(
            MemoryCandidateRow.tenant_id == row.tenant_id,
            MemoryCandidateRow.subject_identity_id == row.subject_identity_id,
        )
        if predicates:
            candidates = candidates.where(MemoryCandidateRow.predicate.in_(predicates))
        rows = (await session.execute(candidates)).all()
        plan["candidate_ids"] = [candidate for candidate, _ in rows]
        plan["source_message_ids"] = sorted({source for _, source in rows if source is not None})
    if ForgetTarget.COMMITMENT in targets and (not predicates or "commitment" in predicates):
        plan["commitment_ids"] = list(
            await session.scalars(
                select(CommitmentRow.commitment_id).where(
                    CommitmentRow.tenant_id == row.tenant_id,
                    CommitmentRow.created_by_identity_id == row.subject_identity_id,
                )
            )
        )
    return plan


def _targets_from(values: Sequence[str]) -> frozenset[ForgetTarget]:
    """兼容新增目标：旧确认请求也必须覆盖后来加入的承诺记忆。"""
    known: set[ForgetTarget] = set()
    for value in values:
        try:
            known.add(ForgetTarget(value))
        except ValueError:
            continue
    if "commitment" not in values:
        known.add(ForgetTarget.COMMITMENT)
    return frozenset(known) or DEFAULT_TARGETS


def _invalidation_fact_id(
    identity_id: str,
    predicate: str,
    at: datetime,
    value: str,
    invalidated_source_message_id: str,
) -> str:
    digest = hashlib.sha256(
        (
            f"{identity_id}\x00{predicate}\x00{at.isoformat()}\x00{value}"
            f"\x00{invalidated_source_message_id}"
        ).encode()
    ).hexdigest()
    return f"fact_{digest[:32]}"


def _to_domain(row: FactRecordRow, *, source_message_id: str | None = None) -> FactRecord:
    from nexus.shared.domain.sensitivity import Sensitivity

    return FactRecord(
        fact_id=row.fact_id,
        subject_identity_id=row.subject_identity_id,
        predicate=row.predicate,
        scope=row.scope,
        value=row.value,
        status=FactStatus(row.status),
        valid_from=row.valid_from,
        source_candidate_id=row.source_candidate_id,
        source_message_id=source_message_id,
        sensitivity=Sensitivity(row.sensitivity),
        valid_to=row.valid_to,
        supersedes_id=row.supersedes_id,
        superseded_by_id=row.superseded_by_id,
        confidence=row.confidence,
    )


def _commitment_values(commitment: Commitment) -> dict[str, object]:
    return {
        "commitment_id": commitment.commitment_id,
        "tenant_id": commitment.tenant_id,
        "workspace_id": commitment.workspace_id,
        "conversation_id": commitment.conversation_id,
        "created_by_identity_id": commitment.created_by_identity_id,
        "created_by_channel_user_id": commitment.created_by_channel_user_id,
        "debtor_channel_user_id": commitment.debtor_channel_user_id,
        "debtor_label": commitment.debtor_label,
        "creditor_channel_user_id": commitment.creditor_channel_user_id,
        "creditor_label": commitment.creditor_label,
        "obligation": commitment.obligation,
        "source_message_id": commitment.source_message_id,
        "source_quote": commitment.source_quote,
        "status": commitment.status.value,
        "requested_at": commitment.requested_at,
        "confirmed_at": commitment.confirmed_at,
        "completed_at": commitment.completed_at,
        "completion_message_id": commitment.completion_message_id,
        "completion_quote": commitment.completion_quote,
    }


def _to_commitment(row: CommitmentRow) -> Commitment:
    return Commitment(
        commitment_id=row.commitment_id,
        tenant_id=row.tenant_id,
        workspace_id=row.workspace_id,
        conversation_id=row.conversation_id,
        created_by_identity_id=row.created_by_identity_id,
        created_by_channel_user_id=row.created_by_channel_user_id,
        debtor_channel_user_id=row.debtor_channel_user_id,
        debtor_label=row.debtor_label,
        creditor_channel_user_id=row.creditor_channel_user_id,
        creditor_label=row.creditor_label,
        obligation=row.obligation,
        source_message_id=row.source_message_id,
        source_quote=row.source_quote,
        status=CommitmentStatus(row.status),
        requested_at=row.requested_at,
        confirmed_at=row.confirmed_at,
        completed_at=row.completed_at,
        completion_message_id=row.completion_message_id,
        completion_quote=row.completion_quote,
    )
