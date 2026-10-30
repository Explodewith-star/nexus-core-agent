"""事务边界 Port。

一个用例 = 一个 UnitOfWork = 一个事务。仓储实例由 UnitOfWork 提供，
保证它们共享同一个数据库会话。
"""

from __future__ import annotations

from types import TracebackType
from typing import Protocol, Self, runtime_checkable


@runtime_checkable
class UnitOfWork(Protocol):
    """事务边界。未显式 commit 的上下文的退出等同于回滚。"""

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...
