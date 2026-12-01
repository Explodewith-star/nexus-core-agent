"""遗忘执行器（P5-R5）。

领域层（``domain/forget.py``）已经能完整表达"要删哪些地方"；这里负责真正
动手，并把每一处的结果写进 ``forget_requests.completed_targets``。

三条不可妥协的规则：

1. **物理删除，不是标记**。标记成 RETRACTED 的行仍会被检索到，等于没删。
2. **向量索引必须一起清**。这是最容易漏、也最容易"以为做了"的一步：事实
   删了，但当初那句话的向量还在，语义召回照样能把它捞回来。所以除了删
   事实自身的向量，还要按**被遗忘的值**去清包含它的消息向量。
   方向刻意选"宁可多删"——隐私场景下，残留的代价远大于多删一句闲聊。
3. **不留痕迹地留痕**。``forget_requests`` 与 ``audit_log`` 记录"发生过遗忘"，
   但 ``detail`` 里**不放被删的内容**：审计是"记住了什么被删"，不是删掉的备份。

关于 ``GRAPH_PROJECTION`` / ``SUMMARY`` / ``CACHE``：这三个子系统目前不存在，
所以标记为 ``not_applicable`` 而不是"成功"。把它们算成成功会让审计说谎——
将来真的接入图谱投影时，会以为历史请求已经清过了。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace
from typing import Protocol, runtime_checkable

import structlog

from nexus.modules.knowledge.application.ports import (
    ForgetRequestLog,
    ForgetRun,
    ForgetStore,
    ForgotFacts,
)
from nexus.modules.knowledge.domain.forget import ForgetRequest, ForgetTarget
from nexus.modules.knowledge.domain.taxonomy import _SET_SEPARATOR
from nexus.shared.application.audit import AuditEntry, AuditTrail
from nexus.shared.application.clock import Clock

LOGGER = structlog.get_logger(__name__)

#: 尚未实现、当前也无需清理的目标。**不能算作已完成**。
NOT_APPLICABLE: frozenset[ForgetTarget] = frozenset(
    {
        ForgetTarget.GRAPH_PROJECTION,
        ForgetTarget.SUMMARY,
        ForgetTarget.CACHE,
    }
)

#: 单个值的最大清理片段长度。太长的"值"不像实体名，多半是抽取跑偏了，
#: 拿它去 LIKE 匹配会误删大量无关消息。
_MAX_FRAGMENT_CHARS = 24


class _ManualReviewRequiredError(RuntimeError):
    pass


class _MissingPrerequisiteError(RuntimeError):
    pass


@runtime_checkable
class VectorPurger(Protocol):
    """清理向量索引。实现由组合根注入（目前是会话模块的情节召回仓储）。

    刻意只声明结构而不 import 任何模块的实现：知识模块不该知道
    "消息属于会话模块"这件事，它只知道"有些向量是按内容可定位的"。
    结构型 Protocol 让两边互不相识也能对上。
    """

    async def purge_objects(
        self, *, tenant_id: str, object_type: str, object_ids: Sequence[str]
    ) -> int:
        """按对象坐标删向量。"""
        ...

    async def purge_sources(self, *, tenant_id: str, source_message_ids: Sequence[str]) -> int:
        """封存并清理已失效来源及其派生向量。"""
        ...

    async def purge_containing_text(
        self, *, tenant_id: str, subject_identity_id: str, fragments: Sequence[str]
    ) -> int:
        """删掉正文包含任一片段的向量。"""
        ...


class SubjectForgetter(Protocol):
    async def forget(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
    ) -> int: ...


class EpisodeForgetter(Protocol):
    async def forget_with_counts(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
        source_message_ids: Sequence[str],
        fragments: Sequence[str],
    ) -> tuple[int, int]: ...


@dataclass(frozen=True, kw_only=True)
class ForgetOutcome:
    request_id: int
    status: str
    """``completed``（全部目标都有结论）或 ``partial``（有目标失败）。"""

    completed_targets: tuple[str, ...] = ()
    not_applicable_targets: tuple[str, ...] = ()
    failed_targets: tuple[str, ...] = ()
    deleted_facts: int = 0
    deleted_candidates: int = 0
    deleted_commitments: int = 0
    deleted_episodes: int = 0
    deleted_social: int = 0
    deleted_vectors: int = 0
    error: str | None = None

    @property
    def succeeded(self) -> bool:
        return not self.failed_targets


@dataclass
class _Progress:
    """一次执行过程中的累计状态。"""

    completed: list[str] = field(default_factory=list)
    not_applicable: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    facts: ForgotFacts = field(default_factory=ForgotFacts)
    facts_done: bool = False
    """事实只删一次。

    不能靠"``facts.count == 0`` 就再删一次"来判断：目标按名字排序执行，
    ``fact_history`` 排在 ``structured_fact`` 前面，于是第一次删完拿到 2 条，
    第二次再删拿到 0 条并**覆盖**掉前一次的结果——向量按值清理就静默丢了。
    """

    deleted_candidates: int = 0
    deleted_commitments: int = 0
    deleted_episodes: int = 0
    deleted_social: int = 0
    deleted_vectors: int = 0


class ForgetExecutor:
    """执行一次遗忘请求。"""

    def __init__(
        self,
        *,
        store: ForgetStore,
        vectors: VectorPurger | None,
        requests: ForgetRequestLog,
        audit: AuditTrail,
        clock: Clock,
        episodes: EpisodeForgetter | None = None,
        social: SubjectForgetter | None = None,
        encounters: SubjectForgetter | None = None,
        request_guard: Callable[[int, str], AbstractAsyncContextManager[bool]] | None = None,
    ) -> None:
        self._store = store
        self._vectors = vectors
        self._requests = requests
        self._audit = audit
        self._clock = clock
        self._episodes = episodes
        self._social = social
        #: 跨会话记忆的接触时间线（C1）。漏了它，"忘掉这个人"之后
        #: 「最近认识谁」还是能把他说出来。
        self._encounters = encounters
        self._request_guard = request_guard

    async def execute(
        self,
        request: ForgetRequest,
        *,
        tenant_id: str,
        requested_by: str = "",
        status: str = "pending",
    ) -> ForgetOutcome:
        # 请求人写进领域对象：审计要用它区分"用户要求"和"系统触发"。
        if requested_by and not request.requested_by:
            request = replace(request, requested_by=requested_by)
        request_id = await self._requests.open(
            tenant_id=tenant_id,
            request=request,
            requested_by=request.requested_by,
            status=status,
        )
        result = await self.resume(request_id=request_id, tenant_id=tenant_id)
        if result is None:
            raise RuntimeError("新登记的遗忘请求无法开始")
        return result

    async def resume(self, *, request_id: int, tenant_id: str) -> ForgetOutcome | None:
        """执行一条**已登记**的请求（用户确认后走这里）。

        用同一行而不是另起一条：一次遗忘只该有一条记录，否则审计里会出现
        "请求 A 等确认""请求 B 执行完毕"两条，看不出它们是一件事。
        读不到行时返回 ``None``。
        """
        if self._request_guard is not None:
            async with self._request_guard(request_id, tenant_id) as acquired:
                if not acquired:
                    return None
                return await self._resume(request_id, tenant_id)
        return await self._resume(request_id, tenant_id)

    async def _resume(self, request_id: int, tenant_id: str) -> ForgetOutcome | None:
        run = await self._requests.begin(request_id=request_id, tenant_id=tenant_id)
        if run is None:
            LOGGER.warning("forget.resume_not_available", request_id=request_id)
            return None
        return await self._run(request_id=request_id, run=run, tenant_id=tenant_id)

    async def _run(self, *, request_id: int, run: ForgetRun, tenant_id: str) -> ForgetOutcome:
        request = run.request
        progress = _Progress(completed=list(run.completed_targets))
        fact_targets = (ForgetTarget.STRUCTURED_FACT, ForgetTarget.FACT_HISTORY)
        targets = sorted(request.targets, key=lambda item: (item not in fact_targets, item.value))
        recovery_requires_review = run.previous_status == "partial" or any(
            target.value in run.completed_targets for target in fact_targets
        )
        replaying = self._request_guard is not None and run.previous_status != "pending"

        for target in targets:
            if target.value in progress.completed and target not in fact_targets:
                continue
            try:
                await self._run_target(
                    target,
                    request=request,
                    tenant_id=tenant_id,
                    progress=progress,
                    request_id=request_id,
                    run=run,
                    replaying=replaying,
                )
                if (
                    (
                        recovery_requires_review
                        or (replaying and progress.facts.fact_ids)
                        or (progress.facts.recovered and progress.facts.fact_ids)
                    )
                    and target.value not in run.completed_targets
                    and (
                        target is ForgetTarget.VECTOR_INDEX
                        or (
                            target is ForgetTarget.EPISODE
                            and self._episodes is not None
                            and bool(request.predicates)
                            and "episode" not in request.predicates
                        )
                    )
                ):
                    raise _ManualReviewRequiredError(
                        "已清理可定位的来源，但缺少完整恢复清单，需要人工核验"
                    )
                if _has_unmatchable_values(progress.facts.values) and (
                    target is ForgetTarget.VECTOR_INDEX
                    or (
                        target is ForgetTarget.EPISODE
                        and self._episodes is not None
                        and bool(request.predicates)
                        and "episode" not in request.predicates
                    )
                ):
                    raise _ManualReviewRequiredError("部分遗忘值无法安全匹配关联内容，需要人工核验")
            except Exception as exc:  # 单点失败不该让其余目标被跳过
                reason = (
                    "manual_review_required"
                    if isinstance(exc, _ManualReviewRequiredError)
                    else "missing_prerequisite"
                    if isinstance(exc, _MissingPrerequisiteError)
                    else "target_failed"
                )
                LOGGER.warning(
                    "forget.target_failed",
                    request_id=request_id,
                    target=target.value,
                    reason_code=reason,
                    error_type=type(exc).__name__,
                    database_code=getattr(getattr(exc, "orig", None), "sqlstate", None),
                )
                progress.failed.append(target.value)
            else:
                if (
                    target in NOT_APPLICABLE
                    or (target is ForgetTarget.EPISODE and self._episodes is None)
                    or (target is ForgetTarget.SOCIAL and self._social is None)
                ):
                    progress.not_applicable.append(target.value)
                elif target.value not in progress.completed:
                    progress.completed.append(target.value)

            # 每完成一个目标就落一次状态：中途崩溃时，重跑能看出做到了哪一步。
            # **只记真正做完的**——不适用范围不写进 completed_targets，
            # 否则将来真接入图谱投影时，历史请求会被当成"已经清过了"。
            await self._requests.mark_targets(
                request_id=request_id, tenant_id=tenant_id, completed=progress.completed
            )

        status = "completed" if not progress.failed else "partial"
        now = self._clock.now()
        await self._requests.close(
            request_id=request_id, tenant_id=tenant_id, status=status, at=now
        )
        await self._audit.append(
            AuditEntry(
                tenant_id=tenant_id,
                action="memory_forgotten",
                outcome=status,
                actor_type="user" if request.requested_by else "system",
                actor_id=request.requested_by or None,
                target_type="channel_identity",
                target_id=request.subject_identity_id,
                reason_code=None,
                detail={
                    "request_id": request_id,
                    "predicates": list(request.predicates),
                    "completed_targets": list(progress.completed),
                    "not_applicable_targets": list(progress.not_applicable),
                    "failed_targets": list(progress.failed),
                    "deleted_facts": progress.facts.count,
                    "deleted_candidates": progress.deleted_candidates,
                    "deleted_commitments": progress.deleted_commitments,
                    "deleted_episodes": progress.deleted_episodes,
                    "deleted_social": progress.deleted_social,
                    "deleted_vectors": progress.deleted_vectors,
                },
                occurred_at=now,
            )
        )

        LOGGER.info(
            "forget.executed",
            request_id=request_id,
            status=status,
            facts=progress.facts.count,
            candidates=progress.deleted_candidates,
            commitments=progress.deleted_commitments,
            vectors=progress.deleted_vectors,
            failed=progress.failed,
        )
        return ForgetOutcome(
            request_id=request_id,
            status=status,
            completed_targets=tuple(progress.completed),
            not_applicable_targets=tuple(progress.not_applicable),
            failed_targets=tuple(progress.failed),
            deleted_facts=progress.facts.count,
            deleted_candidates=progress.deleted_candidates,
            deleted_commitments=progress.deleted_commitments,
            deleted_episodes=progress.deleted_episodes,
            deleted_social=progress.deleted_social,
            deleted_vectors=progress.deleted_vectors,
        )

    # ------------------------------------------------------------------ 内部
    async def _run_target(
        self,
        target: ForgetTarget,
        *,
        request: ForgetRequest,
        tenant_id: str,
        progress: _Progress,
        request_id: int,
        run: ForgetRun,
        replaying: bool,
    ) -> None:
        if target in NOT_APPLICABLE:
            return
        if target is ForgetTarget.SOCIAL:
            if self._social is not None:
                if replaying and (
                    not request.predicates
                    or bool({"nickname", "social", "relationship"}.intersection(request.predicates))
                ):
                    raise _ManualReviewRequiredError("缺少社交记忆恢复清单，需要人工核验")
                progress.deleted_social = await self._social.forget(
                    tenant_id=tenant_id,
                    subject_identity_id=request.subject_identity_id,
                    predicates=request.predicates,
                )
            return
        if target is ForgetTarget.EPISODE:
            wide_scope = not request.predicates or "episode" in request.predicates
            if replaying and (
                (self._episodes is not None and wide_scope)
                or (self._encounters is not None and not request.predicates)
            ):
                raise _ManualReviewRequiredError("缺少情节恢复清单，需要人工核验")
            if self._episodes is not None:
                if not wide_scope and not progress.facts_done:
                    raise _MissingPrerequisiteError("缺少事实来源，无法确认相关情节已清理")
                episodes, vectors = await self._episodes.forget_with_counts(
                    tenant_id=tenant_id,
                    subject_identity_id=request.subject_identity_id,
                    predicates=request.predicates,
                    source_message_ids=progress.facts.source_message_ids,
                    fragments=() if replaying else _fragments_of(progress.facts.values),
                )
                progress.deleted_episodes += episodes
                progress.deleted_vectors += vectors
            if self._encounters is not None:
                progress.deleted_episodes += await self._encounters.forget(
                    tenant_id=tenant_id,
                    subject_identity_id=request.subject_identity_id,
                    predicates=request.predicates,
                )
            return

        # 结构化事实与历史版本由同一条 DELETE 一起清掉（按主体+谓词，不按状态筛）。
        # 两个目标都要出现在 completed_targets 里，但只能真的执行一次。
        if target in (ForgetTarget.STRUCTURED_FACT, ForgetTarget.FACT_HISTORY):
            if not progress.facts_done:
                progress.facts = await self._store.delete_facts(
                    tenant_id=tenant_id,
                    subject_identity_id=request.subject_identity_id,
                    predicates=request.predicates,
                    request_id=request_id if self._request_guard is not None else None,
                )
                progress.facts_done = True
            return

        if target is ForgetTarget.PENDING_CANDIDATE:
            if replaying and run.target_plan is None:
                raise _ManualReviewRequiredError("缺少候选记忆恢复清单，需要人工核验")
            progress.deleted_candidates = await self._store.delete_candidates(
                tenant_id=tenant_id,
                subject_identity_id=request.subject_identity_id,
                predicates=request.predicates,
                candidate_ids=run.target_plan.candidate_ids if run.target_plan else None,
            )
            return

        if target is ForgetTarget.COMMITMENT:
            if replaying and run.target_plan is None:
                raise _ManualReviewRequiredError("缺少承诺记忆恢复清单，需要人工核验")
            progress.deleted_commitments = await self._store.delete_commitments(
                tenant_id=tenant_id,
                subject_identity_id=request.subject_identity_id,
                predicates=request.predicates,
                commitment_ids=run.target_plan.commitment_ids if run.target_plan else None,
            )
            return

        if target is ForgetTarget.VECTOR_INDEX:
            if not progress.facts_done:
                raise _MissingPrerequisiteError("缺少事实来源，无法确认相关向量已清理")
            progress.deleted_vectors += await self._purge_vectors(
                tenant_id=tenant_id,
                subject_identity_id=request.subject_identity_id,
                progress=progress,
                replaying=replaying,
            )
            return

    async def _purge_vectors(
        self, *, tenant_id: str, subject_identity_id: str, progress: _Progress, replaying: bool
    ) -> int:
        """清两处向量：事实自身的、以及包含被遗忘值的消息。

        第二处是关键。事实删了但"我住在成都"这句话的向量还在，语义召回
        照样能把它捞回来——那就是"以为删了其实没删"。
        """
        if self._vectors is None:
            raise RuntimeError("向量清理未装配，拒绝把 vector_index 记为已完成")

        deleted = 0
        if progress.facts.fact_ids:
            deleted += await self._vectors.purge_objects(
                tenant_id=tenant_id,
                object_type="fact",
                object_ids=progress.facts.fact_ids,
            )
        if progress.facts.source_message_ids:
            deleted += await self._vectors.purge_sources(
                tenant_id=tenant_id, source_message_ids=progress.facts.source_message_ids
            )

        fragments = () if replaying else _fragments_of(progress.facts.values)
        if fragments:
            deleted += await self._vectors.purge_containing_text(
                tenant_id=tenant_id, subject_identity_id=subject_identity_id, fragments=fragments
            )
        return deleted


def _fragments_of(values: Sequence[str]) -> tuple[str, ...]:
    """把事实值拆成可用于文本匹配的片段。

    集合型谓词的值是 ``摄影、爬山`` 这种拼接串，整串拿去匹配永远不命中，
    所以按分隔符拆开。太长的值直接跳过：那不像实体名。
    """
    fragments: list[str] = []
    for value in values:
        for piece in value.split(_SET_SEPARATOR):
            text = piece.strip()
            if 1 < len(text) <= _MAX_FRAGMENT_CHARS and text not in fragments:
                fragments.append(text)
    return tuple(fragments)


def _has_unmatchable_values(values: Sequence[str]) -> bool:
    return any(
        piece.strip() and not 1 < len(piece.strip()) <= _MAX_FRAGMENT_CHARS
        for value in values
        for piece in value.split(_SET_SEPARATOR)
    )


__all__ = [
    "NOT_APPLICABLE",
    "ForgetExecutor",
    "ForgetOutcome",
    "SubjectForgetter",
    "VectorPurger",
]
