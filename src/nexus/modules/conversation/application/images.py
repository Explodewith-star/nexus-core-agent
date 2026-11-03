from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

import structlog

from nexus.modules.conversation.application.ports import HistoryMessage, PendingMessage
from nexus.shared.application.llm import LlmImage
from nexus.shared.application.media import ImageScope, ImageStore, MediaError

_FOLLOW_UP = re.compile(r"图|照片|表情|梗|什么意思|看懂|这是啥")
_UNAVAILABLE = "这张图片暂时没读到，请重新发送静态图片，我再帮你看。"


def image_refs(content: Mapping[str, Any]) -> tuple[str, ...]:
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ()
    return tuple(
        str(part.get("media_ref") or "")
        for part in parts
        if isinstance(part, dict) and part.get("type") == "image"
    )


def image_failure(content: Mapping[str, Any]) -> str:
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    return next(
        (
            str(part.get("text") or _UNAVAILABLE)[:180]
            for part in parts
            if isinstance(part, dict)
            and part.get("type") == "system"
            and part.get("event") == "media.image_unavailable"
        ),
        "",
    )


async def load_images(
    current: Sequence[PendingMessage],
    history: Sequence[HistoryMessage],
    *,
    store: ImageStore | None,
    at: datetime,
    max_images: int,
    agent_id: str,
    follow_up_text: str = "",
) -> tuple[tuple[LlmImage, ...], str]:
    tail = current[-1]
    candidates = [
        (item.message_id, item.sender_channel_user_id, ref)
        for item in current
        for ref in image_refs(item.content)
        if item.sender_channel_user_id != agent_id
    ]
    failure = next(
        (image_failure(item.content) for item in current if image_failure(item.content)), ""
    )
    if failure:
        return (), failure
    if not candidates and _FOLLOW_UP.search(follow_up_text):
        for item in reversed(history):
            if item.sender_channel_user_id == tail.sender_channel_user_id and timedelta(
                0
            ) <= at - item.occurred_at <= timedelta(minutes=5):
                refs = image_refs(item.content)
                if refs:
                    candidates.extend(
                        (item.message_id, item.sender_channel_user_id, ref) for ref in refs
                    )
                    break
    if not candidates:
        return (), ""
    if store is None:
        return (), "图片理解还没启用，可以先用文字告诉我图片的内容。"
    if len(candidates) > max_images:
        return (), f"这轮图片太多了，一次最多发 {max_images} 张静态图片，我再一起看。"
    images: list[LlmImage] = []
    try:
        for message_id, sender, ref in candidates:
            images.append(
                await store.read(
                    ref,
                    ImageScope(
                        tenant_id=tail.tenant_id,
                        channel_instance_id=tail.channel_instance_id,
                        conversation_id=tail.conversation_id,
                        sender_channel_user_id=sender,
                        message_id=message_id,
                    ),
                    at=at,
                )
            )
    except MediaError as exc:
        structlog.get_logger(__name__).warning(
            "media.load_failed", message_id=tail.message_id, code=exc.code
        )
        return (), (
            "图片处理暂时不可用，请稍后重试。"
            if exc.code == "image_storage_unavailable"
            else _UNAVAILABLE
        )
    return tuple(images), ""
