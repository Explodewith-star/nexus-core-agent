"""Composition helpers for access-control entry points."""

from __future__ import annotations

import re
from collections.abc import Sequence

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.access.api import ChatKind, ChatTarget
from nexus.modules.access.application.admin_commands import (
    ChatTargetResolver,
    TargetLookupUnavailableError,
)
from nexus.modules.conversation.infrastructure.models import ConversationRow
from nexus.modules.identity.infrastructure.models import ChannelIdentityRow

_SPACE = re.compile(r"\s+")
CONTACT_LOOKUP_URL = "http://127.0.0.1:8001/internal/access/resolve-target"


class SqlChatTargetResolver:
    """Resolve names against conversations and identities without crossing module APIs."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def has_direct_identity(
        self, *, tenant_id: str, channel_instance_id: str, channel_user_id: str
    ) -> bool:
        async with self._session_factory() as session:
            return bool(
                await session.scalar(
                    select(ChannelIdentityRow.identity_id).where(
                        ChannelIdentityRow.tenant_id == tenant_id,
                        ChannelIdentityRow.channel_instance_id == channel_instance_id,
                        ChannelIdentityRow.channel_type == "wechat_desktop",
                        ChannelIdentityRow.channel_user_id == channel_user_id,
                        ChannelIdentityRow.last_seen_at.is_not(None),
                    )
                )
            )

    async def find_by_name(
        self, *, tenant_id: str, channel_instance_id: str, name: str
    ) -> Sequence[ChatTarget]:
        normalized = _normalize(name)
        conversation_name = func.lower(
            func.regexp_replace(
                func.trim(ConversationRow.title),
                "[[:space:]]+",
                "",
                "g",
            )
        )
        identity_name = func.lower(
            func.regexp_replace(
                func.trim(ChannelIdentityRow.display_name),
                "[[:space:]]+",
                "",
                "g",
            )
        )
        async with self._session_factory() as session:
            conversations = (
                await session.execute(
                    select(
                        ConversationRow.conversation_id,
                        ConversationRow.kind,
                        ConversationRow.title,
                    ).where(
                        ConversationRow.tenant_id == tenant_id,
                        ConversationRow.channel_instance_id == channel_instance_id,
                        ConversationRow.title.is_not(None),
                        conversation_name == normalized,
                    )
                )
            ).all()
            identities = (
                await session.execute(
                    select(
                        ChannelIdentityRow.channel_user_id,
                        ChannelIdentityRow.display_name,
                    ).where(
                        ChannelIdentityRow.tenant_id == tenant_id,
                        ChannelIdentityRow.channel_instance_id == channel_instance_id,
                        ChannelIdentityRow.display_name.is_not(None),
                        identity_name == normalized,
                    )
                )
            ).all()

        targets: dict[str, ChatTarget] = {}
        for conversation_row in conversations:
            if conversation_row.kind not in {ChatKind.DIRECT.value, ChatKind.GROUP.value}:
                continue
            kind = ChatKind(conversation_row.kind)
            targets[conversation_row.conversation_id] = ChatTarget(
                chat_id=conversation_row.conversation_id,
                kind=kind,
                display_name=conversation_row.title or conversation_row.conversation_id,
            )
        for identity_row in identities:
            targets.setdefault(
                identity_row.channel_user_id,
                ChatTarget(
                    chat_id=identity_row.channel_user_id,
                    kind=ChatKind.DIRECT,
                    display_name=identity_row.display_name or identity_row.channel_user_id,
                ),
            )
        return tuple(sorted(targets.values(), key=lambda item: item.chat_id))


class ChannelContactTargetResolver:
    """Resolve an exact user-supplied name through the local channel contact DB."""

    def __init__(
        self,
        *,
        token: str,
        url: str = CONTACT_LOOKUP_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._token = token
        self._url = url
        self._transport = transport

    async def find_by_name(
        self, *, tenant_id: str, channel_instance_id: str, name: str
    ) -> Sequence[ChatTarget]:
        if not self._token:
            raise TargetLookupUnavailableError("missing internal API token")
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=2.0) as client:
                response = await client.post(
                    self._url,
                    headers={"Authorization": f"Bearer {self._token}"},
                    json={
                        "tenant_id": tenant_id,
                        "channel_instance_id": channel_instance_id,
                        "query": name,
                    },
                )
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TargetLookupUnavailableError("local contact lookup failed") from exc

        if not isinstance(payload, dict) or not isinstance(payload.get("targets"), list):
            raise TargetLookupUnavailableError("invalid local contact lookup response")
        targets: dict[str, ChatTarget] = {}
        for item in payload["targets"]:
            if not isinstance(item, dict):
                raise TargetLookupUnavailableError("invalid contact candidate")
            chat_id = item.get("chat_id")
            display_name = item.get("display_name")
            kind_value = item.get("kind")
            wechat_id = item.get("wechat_id")
            if (
                not isinstance(chat_id, str)
                or not chat_id.strip()
                or not isinstance(display_name, str)
                or not display_name.strip()
                or not isinstance(kind_value, str)
                or (wechat_id is not None and not isinstance(wechat_id, str))
            ):
                raise TargetLookupUnavailableError("invalid contact candidate")
            try:
                kind = ChatKind(kind_value)
            except ValueError as exc:
                raise TargetLookupUnavailableError("invalid contact candidate kind") from exc
            targets[chat_id] = ChatTarget(
                chat_id=chat_id,
                kind=kind,
                display_name=display_name,
                wechat_id=wechat_id,
            )
        return tuple(sorted(targets.values(), key=lambda item: item.chat_id))


class AccessTargetResolver:
    """Combine platform-seen targets with exact local WeChat contact matches."""

    def __init__(
        self,
        database: ChatTargetResolver,
        contacts: ChatTargetResolver,
    ) -> None:
        self._database = database
        self._contacts = contacts

    async def find_by_name(
        self, *, tenant_id: str, channel_instance_id: str, name: str
    ) -> Sequence[ChatTarget]:
        database_targets = await self._database.find_by_name(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            name=name,
        )
        contact_targets = await self._contacts.find_by_name(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            name=name,
        )
        targets = {target.chat_id: target for target in database_targets}
        for target in contact_targets:
            existing = targets.get(target.chat_id)
            if existing is None or (target.wechat_id is not None and existing.wechat_id is None):
                targets[target.chat_id] = target
        return tuple(sorted(targets.values(), key=lambda item: item.chat_id))


def _normalize(value: str) -> str:
    return _SPACE.sub("", value.strip()).casefold()


__all__ = [
    "AccessTargetResolver",
    "ChannelContactTargetResolver",
    "SqlChatTargetResolver",
]
