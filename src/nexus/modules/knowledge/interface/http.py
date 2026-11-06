"""knowledge 模块的内部 HTTP 接口：遗忘。

放在 knowledge 自己的 interface 而不是并进会话的 ``/internal``：
遗忘是知识治理的能力，与"收事件／生成回复"没有任何关系。混在一个
``InternalApi`` 里会让会话模块的接口层被迫认识知识模块的用例。

请求体只暴露**执行所需的最小信息**：

* ``identity_id`` 是内部身份 ID，不是渠道 wxid——接口层不做身份解析，
  那需要一个渠道坐标 + 一次 upsert，属于组合根的职责；
* ``predicates`` 为空表示"忘掉这个人的全部"，这个语义必须显式接受，
  因为它是最危险的一档。
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from nexus.modules.knowledge.application.forget import ForgetExecutor
from nexus.modules.knowledge.domain.forget import ForgetRequest
from nexus.shared.domain.errors import InvalidValueError


class ForgetRequestBody(BaseModel):
    tenant_id: str = Field(min_length=1)
    identity_id: str = Field(min_length=1)
    predicates: list[str] = Field(default_factory=list)
    reason: str = ""
    requested_by: str = ""


class ForgetResponseBody(BaseModel):
    request_id: int
    status: str
    completed_targets: list[str] = Field(default_factory=list)
    not_applicable_targets: list[str] = Field(default_factory=list)
    failed_targets: list[str] = Field(default_factory=list)
    deleted_facts: int = 0
    deleted_candidates: int = 0
    deleted_vectors: int = 0


@dataclass(frozen=True)
class ForgetApi:
    executor: ForgetExecutor


def build_router(api: ForgetApi) -> APIRouter:
    router = APIRouter(tags=["knowledge"])

    @router.post("/forget", response_model=ForgetResponseBody)
    async def forget(payload: ForgetRequestBody) -> ForgetResponseBody:
        try:
            request = ForgetRequest(
                subject_identity_id=payload.identity_id,
                reason=payload.reason,
                predicates=tuple(payload.predicates),
            )
        except InvalidValueError as exc:
            raise HTTPException(
                status_code=422, detail={"code": exc.code, "message": str(exc)}
            ) from exc

        outcome = await api.executor.execute(
            request, tenant_id=payload.tenant_id, requested_by=payload.requested_by
        )

        body = ForgetResponseBody(
            request_id=outcome.request_id,
            status=outcome.status,
            completed_targets=list(outcome.completed_targets),
            not_applicable_targets=list(outcome.not_applicable_targets),
            failed_targets=list(outcome.failed_targets),
            deleted_facts=outcome.deleted_facts,
            deleted_candidates=outcome.deleted_candidates,
            deleted_vectors=outcome.deleted_vectors,
        )
        # 有目标失败时返回 5xx：客户端不该把 partial 当成"删干净了"。
        if not outcome.succeeded:
            raise HTTPException(
                status_code=500,
                detail={
                    "code": "forget_partial",
                    "message": "部分目标清理失败，需人工核验；请勿重复提交新请求",
                    "request_id": body.request_id,
                    "failed_targets": body.failed_targets,
                    **{
                        key: value
                        for key, value in body.model_dump().items()
                        if key not in {"status"}
                    },
                },
            )
        return body

    return router


__all__ = [
    "ForgetApi",
    "ForgetRequestBody",
    "ForgetResponseBody",
    "build_router",
]
