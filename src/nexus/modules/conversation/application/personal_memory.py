"""Deterministic, owner-scoped memory lists for a private conversation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from nexus.modules.conversation.application.ports import PendingMessage
from nexus.modules.conversation.domain.knowledge import KnowledgeEntry
from nexus.modules.conversation.domain.value_objects import ConversationKind
from nexus.modules.knowledge.api import ConversationMemory

_COMMAND = re.compile(r"(查看我的记忆|查看我教过的内容)(?:\s*第([1-9][0-9]{0,4})页)?[。！!]?$")
_PAGE_SIZE = 2


class OwnedTeachingQuery(Protocol):
    async def owned(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        agent_id: str,
        taught_by: str,
        offset: int,
        limit: int,
    ) -> tuple[KnowledgeEntry, ...]: ...


@dataclass(frozen=True, slots=True)
class PersonalMemoryReply:
    reply: str
    action: str = "memory_catalog"


class PersonalMemory:
    def __init__(
        self,
        facts: ConversationMemory,
        teaching: OwnedTeachingQuery,
        *,
        agent_id: str,
    ) -> None:
        self._facts = facts
        self._teaching = teaching
        self._agent = agent_id

    async def intercept(self, item: PendingMessage, *, text: str) -> PersonalMemoryReply | None:
        match = _COMMAND.fullmatch(text.strip())
        if match is None:
            return None
        if item.conversation_kind is not ConversationKind.DIRECT:
            return PersonalMemoryReply("请在私聊里查看自己的记忆。")

        page = int(match.group(2) or 1)
        offset = (page - 1) * _PAGE_SIZE
        if match.group(1) == "查看我的记忆":
            hits = await self._facts.facts_for(
                tenant_id=item.tenant_id,
                channel_type=item.channel_type,
                channel_instance_id=item.channel_instance_id,
                channel_user_id=item.sender_channel_user_id,
                seen_at=item.occurred_at,
            )
            ordered = sorted(hits, key=lambda row: (row.predicate, row.scope, row.fact_id))
            entries = [
                f"{row.label} {row.value[:32]} · "
                f"{row.recorded_at.date() if row.recorded_at else '日期未知'}"
                for row in ordered[offset : offset + _PAGE_SIZE + 1]
            ]
        else:
            teachings = await self._teaching.owned(
                tenant_id=item.tenant_id,
                channel_instance_id=item.channel_instance_id,
                agent_id=self._agent,
                taught_by=item.sender_channel_user_id,
                offset=offset,
                limit=_PAGE_SIZE + 1,
            )
            entries = [
                f"{row.topic[:32]} · {row.valid_from.date()} · {row.lock_state.value}"
                for row in teachings
            ]
        if not entries:
            return PersonalMemoryReply("这一页没有可显示的记忆。")
        lines = [f"第 {page} 页", *entries[:_PAGE_SIZE]]
        if len(entries) > _PAGE_SIZE:
            lines.append(f"继续查看：{match.group(1)} 第{page + 1}页")
        return PersonalMemoryReply("\n".join(lines))
