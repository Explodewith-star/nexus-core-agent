"""数据库基础设施：ORM 基类、引擎与会话工厂。

说明（见 DR-002 务实分层）：只有「纯数据表」（事件、审计、映射、Outbox）直接
使用 SQLAlchemy 模型；有不变量的聚合仍以纯领域模型表示。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """所有 ORM 模型的声明基类。"""


def create_engine(database_url: str, *, echo: bool = False) -> AsyncEngine:
    return create_async_engine(database_url, echo=echo, pool_pre_ping=True)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


@asynccontextmanager
async def session_scope(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """独立会话（用于 relay、脚本等非用例场景）。"""
    async with factory() as session:
        try:
            yield session
        except BaseException:
            await session.rollback()
            raise
