"""FastAPI 应用工厂。

以工厂形式暴露，供 ``uvicorn nexus.bootstrap.api:create_app --factory`` 使用，
避免 import 时就建立数据库连接。

应用生命周期内跑一个 outbox relay 后台任务，把 ``response.ready`` 推送到
Redis Streams。选择在进程内跑而不是独立 worker，理由：

* 当前是单实例单机部署，多一个进程就多一套启停与监控；
* ``OutboxRelay`` 的语义是"至少一次"，消费端必须幂等，
  进程内跑和独立跑在这点上没有区别；
* 关停时必须优雅退出，否则最后一批未投递的事件要等到下次启动。

代价：relay 与 HTTP 共享事件循环，一批投递卡住会拖慢请求。
``batch_size`` 默认 100、单批是纯 IO，实测可接受；若将来 outbox 堆积，
应该拆成独立 worker（见 TD-7）。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import structlog
from fastapi import FastAPI

from nexus import __version__
from nexus.bootstrap.container import Container, build_container
from nexus.modules.conversation.interface.http import InternalApi, build_router


def create_app(container: Container | None = None, *, enable_relay: bool = True) -> FastAPI:
    """``enable_relay=False`` 供测试使用：ASGITransport 本就不会触发 lifespan，
    但显式关掉比依赖这个实现细节更清楚。"""
    app_container = container or build_container()
    log = structlog.get_logger(__name__)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        stop = asyncio.Event()
        task: asyncio.Task[None] | None = None
        if enable_relay:
            task = asyncio.create_task(
                app_container.outbox_relay.run_forever(
                    interval_seconds=app_container.settings.outbox_poll_interval_seconds,
                    stop=stop,
                ),
                name="outbox-relay",
            )
            log.info("app.relay_started")
        try:
            yield
        finally:
            stop.set()
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                log.info("app.relay_stopped")
            await app_container.aclose()

    app = FastAPI(title="nexus", version=__version__, lifespan=lifespan)
    app.include_router(
        build_router(
            InternalApi(
                receive_event=app_container.receive_event_handler,
                produce_response=app_container.produce_response_handler,
                ensure_conversation=app_container.ensure_conversation,
                clock=app_container.clock,
            )
        ),
        prefix="/internal",
    )

    @app.get("/health", tags=["ops"])
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "version": __version__,
            "llm_ready": app_container.llm_ready,
            "relay_enabled": enable_relay,
        }

    return app
