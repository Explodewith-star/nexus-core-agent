"""knowledge 模块的仓储实现（PostgreSQL）。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast

from sqlalchemy import delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.knowledge.application.ports import ForgotFacts, PendingForget
from nexus.modules.knowledge.domain.facts import FactLedger, FactRecord, FactStatus
from nexus.modules.knowledge.domain.forget import DEFAULT_TARGETS, ForgetRequest, ForgetTarget
from nexus.modules.knowledge.domain.memory import MemoryCandidate
from nexus.modules.knowledge.domain.validation import ValidationResult
from nexus.modules.knowledge.infrastructure.models import (
    FactRecordRow,
    ForgetRequestRow,
    MemoryCandidateRow,
)


class SqlFactRepository:
    """事实账本。

    映射说明（数据库列 ↔ 领域字段）：

    * ``supersedes_id`` / ``superseded_by_id`` 是**自引用外键**且 DEFERRABLE，
      所以一次事务里可以同时写"旧记录被取代"和"新记录取代它"，顺序无关；
    * ``status`` 与 ``valid_to`` 的一致性由 ``FactRecord.__post_init__`` 保证，
      库里只存结果，不重复校验。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def load_ledger(self, *, tenant_id: str, subject_identity_id: str) -> FactLedger:
        stmt = (
            select(FactRecordRow)
            .where(
                FactRecordRow.tenant_id == tenant_id,
                FactRecordRow.subject_identity_id == subject_identity_id,
                # SUPERSEDED 是历史，账本只需要"当前有效"与"已撤回"两类：
                # 前者用于渲染与冲突判断，后者用于避免把撤回过的值再写回来。
                FactRecordRow.status.in_([FactStatus.ACTIVE.value, FactStatus.RETRACTED.value]),
            )
            .order_by(FactRecordRow.valid_from)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return FactLedger(facts=tuple(_to_domain(row) for row in rows))

    async def save(
        self,
        *,
        tenant_id: str,
        workspace_id: str | None,
        records: Sequence[FactRecord],
    ) -> None:
        if not records:
            return
        async with self._session_factory() as session:
            for record in records:
                stmt = (
                    pg_insert(FactRecordRow)
                    .values(
                        fact_id=record.fact_id,
                        tenant_id=tenant_id,
                        workspace_id=workspace_id,
                        subject_identity_id=record.subject_identity_id,
                        predicate=record.predicate,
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
            await session.commit()


class SqlMemoryCandidateRepository:
    """候选审计流。被拒的候选也要落库——"为什么没记住"必须可追溯。"""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def add(
        self,
        *,
        tenant_id: str,
        workspace_id: str | None,
        candidate: MemoryCandidate,
        validation: ValidationResult,
        validated_at: datetime,
        resulting_fact_id: str | None,
    ) -> None:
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
                source_ref=candidate.source_ref or None,
                text_snippet=candidate.text_snippet or None,
                sensitivity=candidate.sensitivity.value,
                occurred_at=candidate.occurred_at,
                validation_status=validation.status.value,
                validation_reasons=[reason.value for reason in validation.reasons],
                validated_at=validated_at,
                resulting_fact_id=resulting_fact_id,
            )
            .on_conflict_do_nothing(index_elements=["candidate_id"])
        )
        async with self._session_factory() as session:
            await session.execute(stmt)
            await session.commit()


class SqlForgetStore:
    """``ForgetStore`` 的实现：物理删除。

    两条 DELETE 都按 ``(tenant_id, subject_identity_id[, predicate])`` 定位，
    不按状态筛——**历史版本也要一起消失**。留着 SUPERSEDED 的旧值等于
    "用户说忘掉成都，但成都还躺在历史里"。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def delete_facts(
        self, *, tenant_id: str, subject_identity_id: str, predicates: Sequence[str]
    ) -> ForgotFacts:
        conditions = [
            FactRecordRow.tenant_id == tenant_id,
            FactRecordRow.subject_identity_id == subject_identity_id,
        ]
        if predicates:
            conditions.append(FactRecordRow.predicate.in_(list(predicates)))

        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(FactRecordRow.fact_id, FactRecordRow.value).where(*conditions)
                )
            ).all()
            if rows:
                await session.execute(delete(FactRecordRow).where(*conditions))
            await session.commit()
        return ForgotFacts(
            fact_ids=tuple(row[0] for row in rows),
            values=tuple(row[1] for row in rows),
        )

    async def delete_candidates(
        self, *, tenant_id: str, subject_identity_id: str, predicates: Sequence[str]
    ) -> int:
        conditions = [
            MemoryCandidateRow.tenant_id == tenant_id,
            MemoryCandidateRow.subject_identity_id == subject_identity_id,
        ]
        if predicates:
            conditions.append(MemoryCandidateRow.predicate.in_(list(predicates)))
        async with self._session_factory() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(delete(MemoryCandidateRow).where(*conditions)),
            )
            await session.commit()
        return int(result.rowcount or 0)


class SqlForgetRequestLog:
    """``forget_requests`` 的三步写入。行本身永不删除。"""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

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

    async def load(self, *, request_id: int) -> ForgetRequest | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(ForgetRequestRow).where(ForgetRequestRow.request_id == request_id)
                )
            ).scalar_one_or_none()
        if row is None:
            return None
        return ForgetRequest(
            subject_identity_id=row.subject_identity_id,
            reason=row.reason,
            predicates=tuple(row.predicates or ()),
            targets=_targets_from(row.targets or ()),
            requested_by=row.requested_by,
        )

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

    async def mark_targets(self, *, request_id: int, completed: Sequence[str]) -> None:
        async with self._session_factory() as session:
            await session.execute(
                update(ForgetRequestRow)
                .where(ForgetRequestRow.request_id == request_id)
                .values(completed_targets=sorted(completed))
            )
            await session.commit()

    async def close(self, *, request_id: int, status: str, at: datetime) -> None:
        async with self._session_factory() as session:
            await session.execute(
                update(ForgetRequestRow)
                .where(ForgetRequestRow.request_id == request_id)
                .values(status=status, completed_at=at)
            )
            await session.commit()


def _targets_from(values: Sequence[str]) -> frozenset[ForgetTarget]:
    """库里存的是字符串数组；认不出的值直接忽略（老数据或未来新增项）。"""
    known: set[ForgetTarget] = set()
    for value in values:
        try:
            known.add(ForgetTarget(value))
        except ValueError:
            continue
    return frozenset(known) or DEFAULT_TARGETS


def _to_domain(row: FactRecordRow) -> FactRecord:
    from nexus.shared.domain.sensitivity import Sensitivity

    return FactRecord(
        fact_id=row.fact_id,
        subject_identity_id=row.subject_identity_id,
        predicate=row.predicate,
        value=row.value,
        status=FactStatus(row.status),
        valid_from=row.valid_from,
        source_candidate_id=row.source_candidate_id,
        sensitivity=Sensitivity(row.sensitivity),
        valid_to=row.valid_to,
        supersedes_id=row.supersedes_id,
        superseded_by_id=row.superseded_by_id,
        confidence=row.confidence,
    )
