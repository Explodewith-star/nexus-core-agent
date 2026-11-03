from __future__ import annotations

import structlog
from fastapi import APIRouter, HTTPException, Request

from nexus.modules.access.api import AccessControl
from nexus.shared.application.clock import Clock
from nexus.shared.application.media import ImageScope, ImageStore, MediaError
from nexus.shared.infra.media import MAX_IMAGE_BYTES


def build_media_router(
    store: ImageStore | None,
    *,
    clock: Clock,
    access: AccessControl | None,
    tenant_id: str,
    channel_instance_id: str,
    token_configured: bool,
) -> APIRouter:
    router = APIRouter(tags=["media"])

    @router.post("/media/images")
    async def upload_image(
        request: Request,
        tenant_id: str,
        channel_instance_id: str,
        conversation_id: str,
        sender_channel_user_id: str,
        message_id: str,
    ) -> dict[str, object]:
        if store is None or not token_configured or access is None:
            raise HTTPException(503, detail={"code": "vision_not_ready"})
        scope = ImageScope(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            conversation_id=conversation_id,
            sender_channel_user_id=sender_channel_user_id,
            message_id=message_id,
        )
        if (scope.tenant_id, scope.channel_instance_id) != configured_scope:
            raise HTTPException(403, detail={"code": "image_scope_denied"})
        decision = await access.decide_message(
            tenant_id=scope.tenant_id,
            channel_instance_id=scope.channel_instance_id,
            conversation_id=scope.conversation_id,
            sender_channel_user_id=scope.sender_channel_user_id,
            is_direct_message=not scope.conversation_id.endswith("@chatroom"),
        )
        if not decision.allowed:
            raise HTTPException(403, detail={"code": "image_access_denied"})
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                raise HTTPException(413, detail={"code": "image_size_invalid"})
            data.extend(chunk)
        try:
            image = await store.save(scope, bytes(data), at=clock.now())
        except MediaError as exc:
            structlog.get_logger(__name__).warning("media.upload_rejected", code=exc.code)
            raise HTTPException(
                503 if exc.code in {"image_storage_unavailable", "image_cache_full"} else 422,
                detail={"code": exc.code},
            ) from exc
        return {
            "media_ref": image.media_ref,
            "mime_type": image.mime_type,
            "width": image.width,
            "height": image.height,
        }

    configured_scope = (tenant_id, channel_instance_id)
    return router
