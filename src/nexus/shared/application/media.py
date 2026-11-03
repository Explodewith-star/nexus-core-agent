from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from nexus.shared.application.llm import LlmImage


@dataclass(frozen=True, kw_only=True)
class ImageScope:
    tenant_id: str
    channel_instance_id: str
    conversation_id: str
    sender_channel_user_id: str
    message_id: str


class MediaError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, kw_only=True)
class StoredImage:
    media_ref: str
    mime_type: str
    width: int
    height: int


class ImageStore(Protocol):
    async def save(self, scope: ImageScope, data: bytes, *, at: datetime) -> StoredImage: ...

    async def read(self, ref: str, scope: ImageScope, *, at: datetime) -> LlmImage: ...
