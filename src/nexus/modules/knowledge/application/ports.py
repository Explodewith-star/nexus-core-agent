"""knowledge 模块应用层的 Port。

实现位于 infrastructure；应用层只依赖 Protocol，不依赖 SQLAlchemy。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from nexus.modules.knowledge.domain.facts import FactLedger, FactRecord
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
