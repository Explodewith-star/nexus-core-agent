"""knowledge 模块应用层的 Port。

实现位于 infrastructure；应用层只依赖 Protocol，不依赖 SQLAlchemy。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from nexus.modules.knowledge.domain.commitment import Commitment, CommitmentStatus
from nexus.modules.knowledge.domain.facts import FactLedger, FactRecord
from nexus.modules.knowledge.domain.forget import ForgetRequest
from nexus.modules.knowledge.domain.memory import MemoryCandidate
from nexus.modules.knowledge.domain.validation import ValidationResult


class IdentityResolver(Protocol):
    """渠道坐标 → 内部身份 ID。由 identity 模块实现，组合根注入。

    刻意只声明这一个方法：知识模块不该知道身份模块有 domain / application
    这些分层，也不该知道它怎么存。
    """

    async def resolve(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        display_name: str | None = None,
    ) -> str: ...


class FactRepository(Protocol):
    """事实账本的读写。

    读整本而不是按谓词逐条查：一个人活跃事实通常十几条，一次取回来既能做
    去重/冲突判断，也能直接渲染进 Prompt。逐条查反而多几次往返。
    """

    async def load_ledger(self, *, tenant_id: str, subject_identity_id: str) -> FactLedger:
        """只含 ACTIVE 与 RETRACTED；SUPERSEDED 属于历史，渲染时用不到。"""
        ...

    async def source_invalidated(self, *, tenant_id: str, source_message_id: str) -> bool:
        """Return whether this source has a content-free correction/forget fence."""
        ...

    async def is_correction_message(self, *, tenant_id: str, message_id: str) -> bool:
        """Return whether this message is the explicit correction source for any fence."""
        ...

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
        """Invalidate facts sourced from exactly one message and prevent its replay."""
        ...


@dataclass(frozen=True, kw_only=True)
class MemoryCandidateWrite:
    candidate: MemoryCandidate
    validation: ValidationResult
    resulting_fact_id: str | None


class ObservationCommitStatus(StrEnum):
    COMMITTED = "committed"
    SOURCE_INVALIDATED = "source_invalidated"
    LEDGER_CHANGED = "ledger_changed"


class MemoryCandidateRepository(Protocol):
    """候选审计流。**每条候选都要落库，含被拒的**。"""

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
        """Atomically validate the source and ledger, then write facts and candidates."""
        ...


class CommitmentRepository(Protocol):
    """Source-backed commitments scoped to one conversation."""

    async def find_pending(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        created_by_channel_user_id: str,
    ) -> Commitment | None: ...

    async def add_proposal(self, commitment: Commitment) -> Commitment: ...

    async def confirm(
        self, *, commitment_id: str, created_by_channel_user_id: str, at: datetime
    ) -> Commitment | None: ...

    async def cancel(
        self,
        *,
        commitment_id: str,
        created_by_channel_user_id: str,
        at: datetime,
        expected_status: CommitmentStatus = CommitmentStatus.AWAITING_CONFIRMATION,
    ) -> bool: ...

    async def complete(
        self,
        *,
        commitment_id: str,
        created_by_channel_user_id: str,
        completion_message_id: str,
        completion_quote: str,
        at: datetime,
    ) -> Commitment | None: ...

    async def list_open(self, *, tenant_id: str, conversation_id: str) -> Sequence[Commitment]: ...


class ForgetStore(Protocol):
    """遗忘要删掉的用户数据。**物理删除**，不是标记。

    为什么必须物理删：《数据库设计 v1》§9 写明"残留即可被检索到，等于没删"。
    标记成 RETRACTED 只是领域层的中间态（便于审计说清撤了哪些），
    真正落地时这些行必须消失。
    """

    async def delete_facts(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
        request_id: int | None = None,
    ) -> ForgotFacts:
        """删除该主体的事实（含历史版本）。``predicates`` 为空表示全部。"""
        ...

    async def delete_candidates(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
        candidate_ids: Sequence[str] | None = None,
    ) -> int:
        """删除该主体的候选，返回行数。``predicates`` 为空表示全部。"""
        ...

    async def delete_commitments(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
        commitment_ids: Sequence[str] | None = None,
    ) -> int:
        """删除该主体创建的会话内承诺。"""
        ...


@dataclass(frozen=True, kw_only=True)
class ForgotFacts:
    """已删事实和持久来源坐标，用于清理派生记忆和向量。"""

    fact_ids: tuple[str, ...] = ()
    values: tuple[str, ...] = ()
    source_message_ids: tuple[str, ...] = ()
    recovered: bool = False

    @property
    def count(self) -> int:
        return len(self.fact_ids)


@dataclass(frozen=True, kw_only=True)
class PendingForget:
    """一条等待用户确认的遗忘请求。

    ``requested_at`` 必须带出来：确认要有有效期，否则"三天后随口一句确认"
    就会把数据删掉。
    """

    request_id: int
    requested_at: datetime
    request: ForgetRequest


@dataclass(frozen=True, kw_only=True)
class ForgetTargetPlan:
    candidate_ids: tuple[str, ...]
    commitment_ids: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class ForgetRun:
    request: ForgetRequest
    previous_status: str
    completed_targets: tuple[str, ...] = ()
    target_plan: ForgetTargetPlan | None = None


class ForgetRequestLog(Protocol):
    """``forget_requests`` 表。**永不删除**——它是"我们确实执行了"的唯一凭证。
    分步写而不是一次性写完成态：跨目标没有分布式事务，中断可能留在
    ``executing``；恢复时缺少完整清理清单的目标必须保留 ``partial``。

    状态机::

        awaiting_confirmation → （用户确认）→ pending → executing → completed / partial
                              → （取消或超时）→ cancelled

    确认态必须落库而不是放进程内存：进程重启后用户回"确认"仍然要能执行，
    否则会出现"它问我要不要删，我确认了，它装傻"。
    """

    async def open(
        self,
        *,
        tenant_id: str,
        request: ForgetRequest,
        requested_by: str,
        status: str = "pending",
        requested_at: datetime | None = None,
    ) -> int:
        """登记一条请求，返回 ``request_id``。

        ``requested_at`` 必须由调用方用**与后续判定同一个时钟**传入。默认用
        数据库 ``now()`` 会在"消息时间来自渠道、确认时间也来自渠道"时错位——
        实测就是这条把"确认"永远判成过期。
        """
        ...

    async def begin(self, *, request_id: int, tenant_id: str) -> ForgetRun | None:
        """以租户隔离、排他地开始待执行或部分失败的请求。"""
        ...

    async def find_pending(
        self, *, tenant_id: str, subject_identity_id: str
    ) -> PendingForget | None:
        """最近一条等待确认的请求（含 ``requested_at``，用于判断是否过期）。"""
        ...

    async def transition_confirmation(
        self, *, request_id: int, tenant_id: str, status: str, at: datetime
    ) -> bool:
        """只允许尚未处理的确认请求进入 pending 或 cancelled。"""
        ...

    async def mark_targets(
        self, *, request_id: int, tenant_id: str, completed: Sequence[str]
    ) -> None: ...

    async def close(
        self, *, request_id: int, tenant_id: str, status: str, at: datetime
    ) -> None: ...
