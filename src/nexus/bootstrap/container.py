"""组合根：所有依赖在这里显式装配，不使用隐式容器。"""

from __future__ import annotations

from dataclasses import dataclass

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.receive_event import ReceiveEventHandler
from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork
from nexus.shared.application.clock import Clock
from nexus.shared.infra.clock import SystemClock
from nexus.shared.infra.config import Settings, get_settings
from nexus.shared.infra.db import create_engine, create_session_factory


@dataclass(frozen=True)
class Container:
    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    redis: Redis
    clock: Clock
    receive_event_handler: ReceiveEventHandler


def build_container(settings: Settings | None = None) -> Container:
    settings = settings or get_settings()

    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    redis = Redis.from_url(settings.redis_url)
    clock: Clock = SystemClock()

    handler = ReceiveEventHandler(
        uow_factory=lambda: SqlAlchemyUnitOfWork(session_factory),
        clock=clock,
    )

    return Container(
        settings=settings,
        engine=engine,
        session_factory=session_factory,
        redis=redis,
        clock=clock,
        receive_event_handler=handler,
    )
