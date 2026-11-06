from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

from nexus.modules.knowledge.application.forget import ForgetExecutor, ForgetOutcome
from nexus.modules.knowledge.interface.http import ForgetApi, build_router


async def test_partial_forget_requires_review_instead_of_instructing_retry() -> None:
    executor = AsyncMock(spec=ForgetExecutor)
    executor.execute.return_value = ForgetOutcome(
        request_id=17, status="partial", failed_targets=("vector_index",)
    )
    app = FastAPI()
    app.include_router(build_router(ForgetApi(executor=executor)))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/forget", json={"tenant_id": "t1", "identity_id": "i1"})

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert detail["code"] == "forget_partial"
    assert detail["request_id"] == 17
    assert "人工核验" in detail["message"]
    assert "请重试" not in detail["message"]
