from __future__ import annotations

import httpx
import pytest
from pydantic import ValidationError

from nexus.bootstrap.api import create_app
from nexus.bootstrap.container import build_container
from nexus.shared.infra.config import Settings


def test_creator_requires_a_long_internal_api_token() -> None:
    with pytest.raises(ValidationError, match="NEXUS_INTERNAL_API_TOKEN"):
        Settings(_env_file=None, owner_channel_user_id="wxid_owner")
    with pytest.raises(ValidationError, match="32 个字符"):
        Settings(
            _env_file=None,
            owner_channel_user_id="wxid_owner",
            internal_api_token="short",
        )


async def test_internal_routes_require_the_shared_bearer_token() -> None:
    token = "x" * 32
    settings = Settings(_env_file=None, internal_api_token=token)
    container = build_container(settings)
    app = create_app(container, enable_relay=False, enable_auto_reply=False)
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            missing = await client.post("/internal/events", json={})
            invalid = await client.post(
                "/internal/events",
                json={},
                headers={"Authorization": "Bearer wrong"},
            )
            accepted = await client.post(
                "/internal/events",
                json={},
                headers={"Authorization": f"Bearer {token}"},
            )
            backlog_without_token = await client.get("/internal/tasks/backlog?tenant_id=tenant")
            policy_without_token = await client.get("/internal/access/policy")

        assert missing.status_code == 401
        assert invalid.status_code == 401
        assert accepted.status_code == 422
        assert backlog_without_token.status_code == 401
        assert policy_without_token.status_code == 401
    finally:
        await container.aclose()


async def test_policy_endpoint_is_disabled_without_internal_token() -> None:
    container = build_container(Settings(_env_file=None))
    app = create_app(container, enable_relay=False, enable_auto_reply=False)
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/internal/access/policy")

        assert response.status_code == 503
    finally:
        await container.aclose()


async def test_task_recovery_is_disabled_without_internal_token() -> None:
    container = build_container(Settings(_env_file=None))
    app = create_app(container, enable_relay=False, enable_auto_reply=False)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.post("/internal/tasks/task-id/retry")
            backlog = await client.get("/internal/tasks/backlog?tenant_id=tenant")
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "internal_token_missing"
        assert backlog.status_code == 503
    finally:
        await container.aclose()


async def test_response_preflight_is_disabled_without_internal_token() -> None:
    container = build_container(Settings(_env_file=None))
    app = create_app(container, enable_relay=False, enable_auto_reply=False)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.post(
                "/internal/responses/preflight",
                json={
                    "tenant_id": "tenant-a",
                    "conversation_id": "conversation-a",
                    "channel_instance_id": "instance-a",
                    "source_message_id": "source-a",
                    "response_id": "response-123",
                },
            )
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "internal_token_missing"
    finally:
        await container.aclose()


async def test_media_upload_requires_token_even_before_reading_binary() -> None:
    token = "x" * 32
    container = build_container(Settings(_env_file=None, internal_api_token=token))
    app = create_app(container, enable_relay=False, enable_auto_reply=False)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.post("/internal/media/images", content=b"not an image")
        assert response.status_code == 401
    finally:
        await container.aclose()


async def test_health_marks_vision_disabled_and_no_image_transfer() -> None:
    container = build_container(Settings(_env_file=None, vision_enabled=False))
    app = create_app(container, enable_relay=False, enable_auto_reply=False)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/health")
        vision = response.json()["vision"]
        assert vision == {
            "enabled": False,
            "ready": False,
            "status": "disabled",
            "image_transfer_to_model_enabled": False,
            "image_store_ready": False,
            "vision_model_compatible": True,
        }
    finally:
        await container.aclose()


async def test_voice_quiet_hours_can_be_disabled_independently() -> None:
    container = build_container(
        Settings(_env_file=None, voice_out_enabled=True, voice_out_quiet_hours_enabled=False)
    )
    app = create_app(container, enable_relay=False, enable_auto_reply=False)
    try:
        voice = container.produce_response_handler._voice
        assert voice is not None and voice.quiet_hours is None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/health")
        assert response.json()["voice_out"]["quiet_hours_enabled"] is False
    finally:
        await container.aclose()
