"""Internal access-policy endpoint."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter

from nexus.modules.access.application.service import AccessService


@dataclass(frozen=True)
class AccessApi:
    service: AccessService


def build_router(api: AccessApi) -> APIRouter:
    router = APIRouter(tags=["internal-access"])

    @router.get("/policy")
    async def get_policy(tenant_id: str, channel_instance_id: str) -> dict[str, Any]:
        policy = await api.service.policy(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
        )
        return {
            "etag": f"{policy.version}|{policy.updated_at.isoformat()}",
            "version": policy.version,
            "updated_at": policy.updated_at.isoformat(),
            "tenant_id": policy.tenant_id,
            "channel_instance_id": policy.channel_instance_id,
            "allow": list(policy.allow),
            "deny": list(policy.deny),
            "empty_means_all": policy.empty_means_all,
            "creator_chat_id": policy.creator_chat_id,
        }

    return router


__all__ = ["AccessApi", "build_router"]
