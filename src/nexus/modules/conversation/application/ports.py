"""conversation 模块应用层的 Port 定义。

实现位于 infrastructure；应用层只依赖这些 Protocol，不依赖 SQLAlchemy。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from nexus.modules.conversation.domain.conversation import Conversation
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.shared.application.uow import UnitOfWork


@dataclass(frozen=True, kw_only=True)
class InboundEventRecord:
    """入站事件的持久化形态（不含解析后的领域语义）。"""

    event_id: str
    tenant_id: str
    workspace_id: str | None
    channel_type: str
    channel_instance_id: str
    conversation_id: str
    message_id: str | None
    event_type: str
    occurred_at: datetime
    idempotency_key: str
    payload: Mapping[str, Any]


@dataclass(frozen=True, kw_only=True)
class OutboxMessage:
    """待投递的集成事件。与业务写入同事务落库。"""

    aggregate_type: str
    aggregate_id: str
    event_type: str
    payload: Mapping[str, Any]


class InboundEventRepository(Protocol):
    async def add_if_absent(self, record: InboundEventRecord) -> bool:
        """已存在则返回 False，不做任何写入。

        唯一性由 ``(tenant_id, channel_instance_id, idempotency_key)`` 保证。
        """
        ...


class ConversationRepository(Protocol):
    async def get(self, conversation_id: str) -> Conversation | None: ...

    async def save(self, conversation: Conversation) -> None:
        """以 ``conversation.version`` 作为乐观锁写入；冲突时抛并发错误。"""
        ...


class MessageRepository(Protocol):
    async def add(
        self,
        conversation_id: str,
        message: IncomingMessage,
        content: Mapping[str, Any],
    ) -> None: ...


class OutboxRepository(Protocol):
    async def add(self, message: OutboxMessage) -> None: ...


class ConversationUnitOfWork(UnitOfWork, Protocol):
    """conversation 模块的事务上下文，向用例暴露共享同一会话的仓储。"""

    inbound_events: InboundEventRepository
    conversations: ConversationRepository
    messages: MessageRepository
    outbox: OutboxRepository
