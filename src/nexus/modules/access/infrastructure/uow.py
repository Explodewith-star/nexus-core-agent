"""PostgreSQL transaction boundary for access use cases."""

from __future__ import annotations

from types import TracebackType
from typing import Self

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.access.application.errors import AccessStoreUnavailableError
from nexus.modules.access.application.ports import (
    AccessAuditRepository,
    AccessPolicyStateRepository,
    AccessRoleRepository,
    AdminCommandRepository,
    ChatGrantRepository,
)
from nexus.modules.access.infrastructure.repositories import (
    SqlAccessAuditRepository,
    SqlAccessPolicyStateRepository,
    SqlAccessRoleRepository,
    SqlAdminCommandRepository,
    SqlChatGrantRepository,
)


class SqlAccessUnitOfWork:
    roles: AccessRoleRepository
    grants: ChatGrantRepository
    commands: AdminCommandRepository
    policy_state: AccessPolicyStateRepository
    audit: AccessAuditRepository

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._session: AsyncSession | None = None
        self._committed = False

    async def __aenter__(self) -> Self:
        self._session = self._session_factory()
        self._committed = False
        self.roles = SqlAccessRoleRepository(self._session)
        self.grants = SqlChatGrantRepository(self._session)
        self.commands = SqlAdminCommandRepository(self._session)
        self.policy_state = SqlAccessPolicyStateRepository(self._session)
        self.audit = SqlAccessAuditRepository(self._session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        session = self._session
        if session is None:
            return
        try:
            if not self._committed:
                await session.rollback()
        finally:
            await session.close()
            self._session = None
        if isinstance(exc, SQLAlchemyError):
            raise AccessStoreUnavailableError("访问控制数据库暂不可用") from exc

    async def commit(self) -> None:
        try:
            await self._require_session().commit()
        except SQLAlchemyError as exc:
            raise AccessStoreUnavailableError("访问控制事务提交失败") from exc
        self._committed = True

    async def rollback(self) -> None:
        await self._require_session().rollback()

    def _require_session(self) -> AsyncSession:
        if self._session is None:
            raise RuntimeError("UnitOfWork 必须在 async with 语句内使用")
        return self._session


__all__ = ["SqlAccessUnitOfWork"]
