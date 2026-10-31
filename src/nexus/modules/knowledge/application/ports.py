"""knowledge 模块应用层的 Port。

实现位于 infrastructure；应用层只依赖 Protocol，不依赖 SQLAlchemy。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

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

    async def save(
        self,
        *,
        tenant_id: str,
        workspace_id: str | None,
        records: Sequence[FactRecord],
    ) -> None:
        """按 ``fact_id`` UPSERT。

        取代是把旧记录标 SUPERSEDED + 插一条新记录，所以这里要能同时写
        两种状态的行，不能只 "insert new"。
        """
        ...


class MemoryCandidateRepository(Protocol):
    """候选审计流。**每条候选都要落库，含被拒的**。"""

    async def add(
        self,
        *,
        tenant_id: str,
        workspace_id: str | None,
        candidate: MemoryCandidate,
        validation: ValidationResult,
        validated_at: datetime,
        resulting_fact_id: str | None,
    ) -> None: ...


class ForgetStore(Protocol):
    """遗忘要删掉的用户数据。**物理删除**，不是标记。

    为什么必须物理删：《数据库设计 v1》§9 写明"残留即可被检索到，等于没删"。
    标记成 RETRACTED 只是领域层的中间态（便于审计说清撤了哪些），
    真正落地时这些行必须消失。
    """

    async def delete_facts(
        self, *, tenant_id: str, subject_identity_id: str, predicates: Sequence[str]
    ) -> ForgotFacts:
        """删除该主体的事实（含历史版本）。``predicates`` 为空表示全部。"""
        ...

    async def delete_candidates(
        self, *, tenant_id: str, subject_identity_id: str, predicates: Sequence[str]
    ) -> int:
        """删除该主体的候选，返回行数。``predicates`` 为空表示全部。"""
        ...


@dataclass(frozen=True, kw_only=True)
class ForgotFacts:
    """已删事实的坐标。删完之后仍需用它去清向量索引。"""

    fact_ids: tuple[str, ...] = ()
    values: tuple[str, ...] = ()

    @property
    def count(self) -> int:
        return len(self.fact_ids)


class ForgetRequestLog(Protocol):
    """``forget_requests`` 表。**永不删除**——它是"我们确实执行了"的唯一凭证。

    分三步写而不是一次性写完成态：多存储系统之间没有分布式事务，
    崩溃时留在 ``pending`` 才是诚实的信号。删除操作是幂等的，重跑安全。
    """

    async def open(self, *, tenant_id: str, request: ForgetRequest, requested_by: str) -> int: ...

    async def mark_targets(self, *, request_id: int, completed: Sequence[str]) -> None: ...

    async def close(self, *, request_id: int, status: str, at: datetime) -> None: ...
