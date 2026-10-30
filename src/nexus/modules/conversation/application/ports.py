"""conversation 模块应用层的 Port 定义。

实现位于 infrastructure；应用层只依赖这些 Protocol，不依赖 SQLAlchemy。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from nexus.modules.conversation.domain.autonomy import AutonomyBudget
from nexus.modules.conversation.domain.conversation import Conversation
from nexus.modules.conversation.domain.evidence import EvidenceRef
from nexus.modules.conversation.domain.value_objects import ConversationKind, IncomingMessage
from nexus.modules.conversation.domain.world_state import ConversationState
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


@dataclass(frozen=True, kw_only=True)
class PendingMessage:
    """一条尚未走过参与决策的入站消息，连同它所属会话的归属信息。

    会话字段一并带出，是因为构造回复命令需要 ``tenant_id`` / ``kind``，
    而它们存在 ``conversations`` 上。分开查两次会让桥接层多一次往返，
    也更容易读到不一致的快照。
    """

    message_id: str
    conversation_id: str
    tenant_id: str
    workspace_id: str | None
    channel_type: str
    channel_instance_id: str
    conversation_kind: ConversationKind
    sender_channel_user_id: str
    occurred_at: datetime
    content: Mapping[str, Any]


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


class PendingMessageQuery(Protocol):
    """回答"有哪些入站消息还没决定过要不要回"。

    "决定过"以 ``chat_actions.target_message_id`` 为准：那张表每次决策都写
    一条（**包括 no_reply**），本身就是"这条我想过没有"的审计流。复用它
    不需要新表，也不会出现"审计说没想过、队列说处理过了"的两份真相。

    查询失败意味着桥接这一轮放弃，消息不会被误标为已处理——那正是我们要的
    失败方向。
    """

    async def find_pending(
        self,
        *,
        since: datetime,
        exclude_sender: str | None,
        limit: int,
    ) -> Sequence[PendingMessage]:
        """按 ``occurred_at`` 升序返回 ``since`` 之后、未决策过的消息。

        ``exclude_sender`` 用于滤掉 Agent 自己发的消息。允许为 None 只是
        为了测试方便；生产路径上必须传自身渠道身份，否则会自问自答。
        """
        ...


class ConversationStateRepository(Protocol):
    """World State 快照的读写。

    ``state`` 是 ``conversations`` 行上的 JSONB 列。读不到行返回 None
    （由调用方决定用默认空状态还是报错），避免把"会话不存在"和
    "状态为空"混为一谈。
    """

    async def load(self, conversation_id: str) -> ConversationState | None: ...

    async def save(self, conversation_id: str, state: ConversationState) -> None:
        """行不存在时抛 ``NotFoundError``。"""
        ...


class AutonomyBudgetRepository(Protocol):
    """自治预算快照的读写。行不存在返回 None，由调用方用 ``AutonomyBudget.full`` 初始化。"""

    async def get(self, conversation_id: str) -> AutonomyBudget | None: ...

    async def save(self, conversation_id: str, tenant_id: str, budget: AutonomyBudget) -> None: ...


class ChatActionRepository(Protocol):
    """Agent 行为审计流。**每次决策都要记**，包括"决定不回复"。"""

    async def record(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        kind: str,
        occurred_at: datetime,
        target_message_id: str | None = None,
        reason_code: str | None = None,
        cost_micro_usd: int = 0,
    ) -> None: ...


class EvidenceRepository(Protocol):
    """证据引用的存在性查询。

    只负责回答"这些引用里哪些是真的"，不负责判断够不够用——
    那是 ``verify_claims`` 的职责。
    """

    async def find_existing(self, refs: Sequence[EvidenceRef], *, conversation_id: str) -> set[str]:
        """返回**真实存在且归属于该会话**的引用（``raw`` 形态）。

        会话归属是硬约束：``messages.message_id`` 虽然是全局主键，
        但允许引用其他会话的消息等于开了跨会话信息泄露的口子。
        未接入的类型（当前 ``fact`` / ``doc``）一律不返回，
        由调用方降级处理，而不是假装它存在。
        """
        ...


class OutboxRepository(Protocol):
    async def add(self, message: OutboxMessage) -> None: ...


class ConversationUnitOfWork(UnitOfWork, Protocol):
    """conversation 模块的事务上下文，向用例暴露共享同一会话的仓储。"""

    inbound_events: InboundEventRepository
    conversations: ConversationRepository
    messages: MessageRepository
    states: ConversationStateRepository
    budgets: AutonomyBudgetRepository
    actions: ChatActionRepository
    evidence: EvidenceRepository
    outbox: OutboxRepository
