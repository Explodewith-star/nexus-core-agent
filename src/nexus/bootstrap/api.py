"""FastAPI 应用工厂。

以工厂形式暴露，供 ``uvicorn nexus.bootstrap.api:create_app --factory`` 使用，
避免 import 时就建立数据库连接。
"""

from __future__ import annotations

from fastapi import FastAPI

from nexus import __version__
from nexus.bootstrap.container import Container, build_container
from nexus.modules.conversation.interface.http import build_router


def create_app(container: Container | None = None) -> FastAPI:
    app_container = container or build_container()

    app = FastAPI(title="nexus", version=__version__)
    app.include_router(
        build_router(app_container.receive_event_handler),
        prefix="/internal",
    )

    @app.get("/health", tags=["ops"])
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    return app
