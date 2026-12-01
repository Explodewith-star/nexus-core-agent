"""Deterministic, owner-scoped memory lists for a private conversation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

import structlog

from nexus.modules.conversation.application.ports import MemoryLearningPolicyStore, PendingMessage
from nexus.modules.conversation.domain.knowledge import KnowledgeEntry
from nexus.modules.conversation.domain.memory_control import (
    GroupLearningCommand,
    group_learning_command,
)
from nexus.modules.conversation.domain.value_objects import ConversationKind
from nexus.modules.knowledge.api import CommitmentMemory, ConversationMemory

_COMMAND = re.compile(
    r"(查看我的记忆|查看我教过的内容|查看我的情节|查看我的承诺)"
    r"(?:\s*第([1-9][0-9]{0,4})页)?[。！!]?$"
)
_FACT_EDIT = re.compile(r"(忘掉记忆|更正记忆)\s+([A-Za-z0-9_-]{1,128})(?:\s*[:：]\s*(.{1,200}))?")
_TEACHING_WITHDRAWAL = re.compile(r"撤回授知\s+([A-Za-z0-9_-]{1,128})[。！!]?")
_EPISODE_WITHDRAWAL = re.compile(r"忘掉情节\s+([A-Za-z0-9_-]{1,128})[。！!]?")
_GRANT = re.compile(
    r"(授权授知|撤销授知授权)\s+([A-Za-z0-9_-]{1,128})\s+给\s+"
    r"([A-Za-z0-9_:@.-]{1,160})(?:\s+([1-9][0-9]?)天)?[。！!]?"
)
_GRANT_DECISION = re.compile(
    r"(同意授知|拒绝授知)\s+([A-Za-z0-9_-]{1,128})\s+给\s+([A-Za-z0-9_:@.-]{1,160})[。！!]?"
)
_GRANT_INBOX = re.compile(r"查看待确认授知[。！!]?")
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

    async def withdraw_owned_quote(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        agent_id: str,
        taught_by: str,
        knowledge_id: str,
    ) -> bool: ...

    async def set_owned_grant(
        self,
        item: PendingMessage,
        *,
        agent_id: str,
        knowledge_id: str,
        audience_conversation_id: str,
        expires_at: datetime | None,
        confirmation_at: datetime | None = None,
    ) -> bool: ...

    async def request_owned_confirmation(
        self, item: PendingMessage, *, agent_id: str, knowledge_id: str, now: datetime
    ) -> None: ...

    async def pending_owned_confirmation(
        self, item: PendingMessage, *, agent_id: str, now: datetime, remind: bool
    ) -> tuple[str, str] | None: ...


class OwnedEpisodeStore(Protocol):
    async def owned_page(
        self, item: PendingMessage, *, offset: int, limit: int
    ) -> tuple[str, ...]: ...

    async def withdraw_owned(self, item: PendingMessage, *, episode_id: str) -> bool: ...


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
        learning_policy: MemoryLearningPolicyStore | None = None,
        episodes: OwnedEpisodeStore | None = None,
        commitments: CommitmentMemory | None = None,
    ) -> None:
        self._facts = facts
        self._teaching = teaching
        self._agent = agent_id
        self._learning_policy = learning_policy
        self._episodes = episodes
        self._commitments = commitments

    async def request_confirmation(
        self, item: PendingMessage, *, knowledge_id: str, now: datetime
    ) -> None:
        try:
            await self._teaching.request_owned_confirmation(
                item, agent_id=self._agent, knowledge_id=knowledge_id, now=now
            )
        except Exception as exc:
            structlog.get_logger(__name__).warning(
                "memory.confirmation_request_failed", error_type=type(exc).__name__
            )

    async def confirmation_prompt(
        self, item: PendingMessage, *, now: datetime, remind: bool = True
    ) -> PersonalMemoryReply | None:
        try:
            pending = await self._teaching.pending_owned_confirmation(
                item, agent_id=self._agent, now=now, remind=remind
            )
        except Exception as exc:
            structlog.get_logger(__name__).warning(
                "memory.confirmation_read_failed", error_type=type(exc).__name__
            )
            return None if remind else PersonalMemoryReply("暂时无法读取待确认的授知授权。")
        if pending is None:
            return None
        knowledge_id, audience = pending
        return PersonalMemoryReply(
            f"可以在会话 {audience} 使用你教过的这条内容吗？\n"
            f"同意授知 {knowledge_id} 给 {audience}\n"
            f"拒绝授知 {knowledge_id} 给 {audience}",
            action="memory_teaching_confirmation",
        )

    async def intercept(
        self, item: PendingMessage, *, text: str, now: datetime | None = None
    ) -> PersonalMemoryReply | None:
        if item.conversation_kind is ConversationKind.GROUP and self._learning_policy is not None:
            choice = group_learning_command(text)
            if choice is not None:
                allowed = await self._learning_policy.group_learning_enabled(
                    item.conversation_id, item.sender_channel_user_id
                )
                state = "当前允许符合条件的消息进入学习" if allowed else "你已退出本群的长期学习"
                if choice is GroupLearningCommand.STATUS:
                    state = (
                        "本群消息可用于当前对话。@我、引用我或明确授知会进入长期学习资格检查。"
                        f"{state}。你可发送「退出本群记忆学习」或「恢复本群记忆学习」。"
                    )
                return PersonalMemoryReply(state + ("。" if not state.endswith("。") else ""))
        match = _COMMAND.fullmatch(text.strip())
        edit = _FACT_EDIT.fullmatch(text.strip())
        withdrawal = _TEACHING_WITHDRAWAL.fullmatch(text.strip())
        episode = _EPISODE_WITHDRAWAL.fullmatch(text.strip())
        grant = _GRANT.fullmatch(text.strip())
        decision = _GRANT_DECISION.fullmatch(text.strip())
        inbox = _GRANT_INBOX.fullmatch(text.strip())
        if not any((match, edit, withdrawal, episode, grant, decision, inbox)):
            return None
        if item.conversation_kind is not ConversationKind.DIRECT:
            return PersonalMemoryReply("请在私聊里管理自己的记忆。")

        if edit is not None:
            operation, fact_id, value = edit.groups()
            if (operation == "更正记忆") != bool(value and value.strip()):
                return PersonalMemoryReply("请使用「忘掉记忆 编号」或「更正记忆 编号：新值」。")
            changed = await self._facts.manage_owned_fact(
                tenant_id=item.tenant_id,
                channel_type=item.channel_type,
                channel_instance_id=item.channel_instance_id,
                channel_user_id=item.sender_channel_user_id,
                conversation_id=item.conversation_id,
                source_message_id=item.message_id,
                fact_id=fact_id,
                at=item.occurred_at,
                value=value.strip() if value else None,
            )
            if not changed:
                return PersonalMemoryReply(
                    "这条记录已更新、不可更改或编号不可用。请重新查看我的记忆。"
                )
            return PersonalMemoryReply(
                "已更正这条记忆。" if value else "已从结构化记忆撤下这条记录。"
            )

        if withdrawal is not None:
            changed = await self._teaching.withdraw_owned_quote(
                tenant_id=item.tenant_id,
                channel_instance_id=item.channel_instance_id,
                agent_id=self._agent,
                taught_by=item.sender_channel_user_id,
                knowledge_id=withdrawal.group(1),
            )
            return PersonalMemoryReply(
                "已撤回这条授知。"
                if changed
                else "无法撤回这条原文。请重新查看编号，事实可在「我的记忆」里逐条管理。"
            )

        if episode is not None:
            changed = self._episodes is not None and await self._episodes.withdraw_owned(
                item, episode_id=episode.group(1)
            )
            return PersonalMemoryReply(
                "已撤下本会话的这条情节。"
                if changed
                else "这条情节不可操作，请重新查看本会话中的情节。"
            )

        if inbox is not None:
            return await self.confirmation_prompt(
                item, now=now or item.occurred_at, remind=False
            ) or PersonalMemoryReply("目前没有待确认的授知授权。")

        grant_action = grant or decision
        if grant_action is not None:
            operation, knowledge_id, audience = grant_action.groups()[:3]
            duration = grant.group(4) if grant is not None else None
            days = int(duration or 7)
            if days > 30:
                return PersonalMemoryReply("授权期限须为 1 至 30 天。")
            expires_at = (
                item.occurred_at + timedelta(days=days)
                if operation in {"授权授知", "同意授知"}
                else None
            )
            changed = await self._teaching.set_owned_grant(
                item,
                agent_id=self._agent,
                knowledge_id=knowledge_id,
                audience_conversation_id=audience,
                expires_at=expires_at,
                confirmation_at=(now or item.occurred_at) if decision is not None else None,
            )
            if not changed:
                return PersonalMemoryReply("这条授知或待确认授权不可用，请核对编号和有效期。")
            action = (
                f"授权已记录，有效期 {days} 天。"
                if expires_at
                else ("已拒绝本次授权。" if decision is not None else "已记录撤销授权。")
            )
            return PersonalMemoryReply(action)

        if match is None:
            return None
        page = int(match.group(2) or 1)
        offset = (page - 1) * _PAGE_SIZE
        command = match.group(1)
        if command == "查看我的记忆":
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
                f"{row.recorded_at.date() if row.recorded_at else '日期未知'} · {row.fact_id}"
                for row in ordered[offset : offset + _PAGE_SIZE + 1]
            ]
        elif command == "查看我的情节":
            entries = list(
                await self._episodes.owned_page(item, offset=offset, limit=_PAGE_SIZE + 1)
                if self._episodes is not None
                else ()
            )
        elif command == "查看我的承诺":
            entries = list(
                await self._commitments.owned_page(
                    tenant_id=item.tenant_id,
                    conversation_id=item.conversation_id,
                    channel_user_id=item.sender_channel_user_id,
                    offset=offset,
                    limit=_PAGE_SIZE + 1,
                )
                if self._commitments is not None
                else ()
            )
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
                f"{row.topic[:32]} · {row.valid_from.date()} · {row.knowledge_id}"
                for row in teachings
            ]
        if not entries:
            return PersonalMemoryReply("这一页没有可显示的记忆。")
        lines = [f"第 {page} 页", *entries[:_PAGE_SIZE]]
        if len(entries) > _PAGE_SIZE:
            lines.append(f"继续查看：{match.group(1)} 第{page + 1}页")
        return PersonalMemoryReply("\n".join(lines))
