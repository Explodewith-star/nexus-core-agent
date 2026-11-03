from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from PIL import Image, ImageDraw, PngImagePlugin
from redis.exceptions import RedisError

from nexus.bootstrap.media import build_media_router
from nexus.modules.conversation.application.images import load_images
from nexus.modules.conversation.application.ports import HistoryMessage, PendingMessage
from nexus.modules.conversation.domain.value_objects import ConversationKind
from nexus.shared.application.media import ImageScope, MediaError
from nexus.shared.infra.media import MAX_IMAGE_BYTES, RedisImageStore, normalize_image

NOW = datetime(2026, 11, 1, 12, tzinfo=UTC)
SCOPE = ImageScope(
    tenant_id="t1",
    channel_instance_id="wx-1",
    conversation_id="wxid_peer",
    sender_channel_user_id="wxid_peer",
    message_id="wxid_peer:123",
)


def picture(*, animated: bool = False, size: tuple[int, int] = (32, 16)) -> bytes:
    out = io.BytesIO()
    image = Image.new("RGB", size, "red")
    if animated:
        image.save(
            out,
            format="GIF",
            save_all=True,
            append_images=[Image.new("RGB", size, "blue")],
            duration=50,
            loop=0,
        )
    else:
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("private", "do-not-preserve")
        image.save(out, format="PNG", pnginfo=metadata)
    return out.getvalue()


def store() -> tuple[RedisImageStore, AsyncMock]:
    client = AsyncMock()
    client.get.return_value = None
    client.eval.return_value = 1
    return RedisImageStore(client), client


async def saved_image() -> tuple[RedisImageStore, AsyncMock, str]:
    images, client = store()
    saved = await images.save(SCOPE, picture(), at=NOW)
    client.get.return_value = client.eval.call_args.args[4]
    return images, client, saved.media_ref


async def test_cache_full_is_not_reported_as_a_successful_upload() -> None:
    images, client = store()
    client.eval.return_value = 0
    with pytest.raises(MediaError, match="image_cache_full"):
        await images.save(SCOPE, picture(), at=NOW)


async def test_storage_failure_is_explicit_and_does_not_return_a_reference() -> None:
    images, client = store()
    client.eval.side_effect = RedisError("offline")
    with pytest.raises(MediaError, match="image_storage_unavailable"):
        await images.save(SCOPE, picture(), at=NOW)


def pending(ref: str, **overrides: object) -> PendingMessage:
    item = PendingMessage(
        **{
            name: value
            for name, value in {
                "tenant_id": "t1",
                "channel_instance_id": "wx-1",
                "conversation_id": "wxid_peer",
                "sender_channel_user_id": "wxid_peer",
                "message_id": SCOPE.message_id,
                "workspace_id": "w1",
                "channel_type": "wechat_desktop",
                "conversation_kind": ConversationKind.DIRECT,
                "occurred_at": NOW,
                "content": {"parts": [{"type": "image", "media_ref": ref}]},
                **overrides,
            }.items()
        }  # type: ignore[arg-type]
    )
    return item


def test_normalization_removes_metadata_and_limits_dimensions() -> None:
    data, mime, width, height = normalize_image(picture(size=(5000, 1250)))
    assert (mime, width, height) == ("image/png", 4096, 1024)
    with Image.open(io.BytesIO(data)) as image:
        assert "private" not in image.info
        assert not image.getexif()


def test_4k_screenshot_is_not_downscaled_to_an_unreadable_preview() -> None:
    _, _, width, height = normalize_image(picture(size=(3840, 2160)))
    assert (width, height) == (3840, 2160)


def test_png_screenshot_keeps_thin_lines_losslessly() -> None:
    image = Image.new("RGB", (64, 64), "white")
    ImageDraw.Draw(image).line((1, 0, 1, 63), fill="red", width=1)
    out = io.BytesIO()
    image.save(out, format="PNG")
    normalized, mime, _, _ = normalize_image(out.getvalue())
    assert mime == "image/png"
    with Image.open(io.BytesIO(normalized)) as result:
        assert result.tobytes() == image.tobytes()


def test_transparent_png_does_not_keep_exif_metadata() -> None:
    out = io.BytesIO()
    image = Image.new("RGBA", (40, 30), (0, 0, 0, 50))
    exif = Image.Exif()
    exif[270] = "private"
    image.save(out, format="PNG", exif=exif)
    normalized, mime, _, _ = normalize_image(out.getvalue())
    assert mime == "image/png"
    with Image.open(io.BytesIO(normalized)) as clean:
        assert not clean.getexif()


@pytest.mark.parametrize(
    "data,code",
    [
        (b"not an image", "image_invalid"),
        (b"x" * (MAX_IMAGE_BYTES + 1), "image_size_invalid"),
        (picture(animated=True), "animated_image_not_supported"),
        (picture(size=(5000, 4100)), "image_pixels_exceeded"),
    ],
)
def test_invalid_or_animated_inputs_are_not_silently_accepted(data: bytes, code: str) -> None:
    with pytest.raises(MediaError, match=code):
        normalize_image(data)


async def test_image_is_bound_to_message_scope_with_redis_expiry() -> None:
    images, client, ref = await saved_image()
    image = await images.read(ref, SCOPE, at=NOW)
    assert image.source_message_id == SCOPE.message_id
    assert image.mime_type == "image/png"
    assert "do-not-preserve" not in client.eval.call_args.args[4]
    assert client.eval.call_args.args[5:] == (3600, 32 * 1024 * 1024)
    with pytest.raises(MediaError, match="image_missing_or_expired"):
        await images.read(ref, SCOPE, at=NOW + timedelta(hours=1))


@pytest.mark.parametrize(
    "field",
    [
        "tenant_id",
        "channel_instance_id",
        "conversation_id",
        "sender_channel_user_id",
        "message_id",
    ],
)
async def test_image_cannot_be_reused_in_a_different_scope(field: str) -> None:
    images, _, ref = await saved_image()
    with pytest.raises(MediaError, match="image_scope_mismatch"):
        await images.read(ref, replace(SCOPE, **{field: "other"}), at=NOW)


async def test_tampered_image_is_rejected_without_model_input() -> None:
    images, client, ref = await saved_image()
    record = json.loads(client.get.return_value)
    record["data"] = "YWRkZWQ="
    client.get.return_value = json.dumps(record)
    with pytest.raises(MediaError, match="image_integrity_failed"):
        await images.read(ref, SCOPE, at=NOW)


async def test_invalid_url_or_path_is_never_resolved() -> None:
    images, client = store()
    for ref in ("https://example.com/image.png", "..\\secret", "image:bad"):
        with pytest.raises(MediaError, match="image_reference_invalid"):
            await images.read(ref, SCOPE, at=NOW)
    client.get.assert_not_called()


async def test_turn_loads_original_scope_and_fails_explicitly_for_missing_image() -> None:
    images, client, ref = await saved_image()
    loaded, error = await load_images(
        (pending(ref),),
        (),
        store=images,
        at=NOW,
        max_images=3,
        agent_id="self",
    )
    assert not error and len(loaded) == 1
    client.get.return_value = None
    loaded, error = await load_images(
        (pending(ref),),
        (),
        store=images,
        at=NOW,
        max_images=3,
        agent_id="self",
    )
    assert not loaded and error


async def test_image_count_limit_does_not_load_a_partial_turn() -> None:
    images, client, ref = await saved_image()
    loaded, error = await load_images(
        (pending(ref, content={"parts": [{"type": "image", "media_ref": ref}] * 4}),),
        (),
        store=images,
        at=NOW,
        max_images=3,
        agent_id="self",
    )
    assert not loaded and "3" in error
    client.get.assert_not_called()


async def test_follow_up_only_reuses_same_senders_recent_image() -> None:
    images, client, ref = await saved_image()
    prior = HistoryMessage(
        message_id=SCOPE.message_id,
        sender_channel_user_id="wxid_peer",
        occurred_at=NOW,
        content=pending(ref).content,
    )
    loaded, error = await load_images(
        (
            pending(
                ref, message_id="new", content={"parts": [{"type": "text", "text": "这图啥意思"}]}
            ),
        ),
        (prior,),
        store=images,
        at=NOW + timedelta(seconds=10),
        max_images=3,
        agent_id="self",
        follow_up_text="这图啥意思",
    )
    assert not error and loaded[0].source_message_id == SCOPE.message_id
    client.get.reset_mock()
    loaded, _ = await load_images(
        (pending(ref, message_id="new", content={"parts": []}),),
        (replace(prior, sender_channel_user_id="someone-else"),),
        store=images,
        at=NOW,
        max_images=3,
        agent_id="self",
        follow_up_text="这图啥意思",
    )
    assert not loaded
    client.get.assert_not_called()


async def test_upload_refuses_disabled_scope_and_denied_access_before_storage() -> None:
    from fastapi import FastAPI

    class Clock:
        def now(self) -> datetime:
            return NOW

    images, client = store()
    access = Mock()
    access.decide_message = AsyncMock(return_value=Mock(allowed=False))
    app = FastAPI()
    app.include_router(
        build_media_router(
            images,
            clock=Clock(),
            access=access,
            tenant_id="t1",
            channel_instance_id="wx-1",
            token_configured=True,
        )
    )
    params = {
        "tenant_id": "other",
        "channel_instance_id": "wx-1",
        "conversation_id": "wxid_peer",
        "sender_channel_user_id": "wxid_peer",
        "message_id": SCOPE.message_id,
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        denied_scope = await http.post("/media/images", params=params, content=picture())
        assert denied_scope.status_code == 403
        access.decide_message.assert_not_called()
        params["tenant_id"] = "t1"
        denied_access = await http.post("/media/images", params=params, content=picture())
        assert denied_access.status_code == 403
        client.eval.assert_not_called()
        access.decide_message.return_value = Mock(allowed=True)
        accepted = await http.post("/media/images", params=params, content=picture())
        assert accepted.status_code == 200
        assert accepted.json()["media_ref"].startswith("image:")
