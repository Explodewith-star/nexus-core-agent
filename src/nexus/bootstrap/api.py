"""FastAPI 应用工厂。

以工厂形式暴露，供 ``uvicorn nexus.bootstrap.api:create_app --factory`` 使用，
避免 import 时就建立数据库连接。
"""

from __future__ import annotations

from fastapi import FastAPI

from nexus import __version__
from nexus.bootstrap.container import Container, build_container
from nexus.modules.conversation.interface.http import InternalApi, build_router


def create_app(container: Container | None = None) -> FastAPI:
    app_container = container or build_container()

    app = FastAPI(title="nexus", version=__version__)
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
        }

    return app
