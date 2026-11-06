"""conversation 模块的事务实现。

一个用例 = 一个 UnitOfWork = 一个数据库事务。
未显式 ``commit()`` 就退出上下文，等同于回滚。
"""

from __future__ import annotations

from types import TracebackType
from typing import Self

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.ports import (
    AgentMindRepository,
    AgentReflectionRepository,
    AgentThoughtRepository,
    AutonomyBudgetRepository,
    ChatActionRepository,
    ConversationRepository,
    ConversationStateRepository,
    EvidenceRepository,
    InboundEventRepository,
    MessageRepository,
    NudgeLedger,
    OutboxRepository,
    PreferenceRepository,
)
from nexus.modules.conversation.application.social import SocialRepository
from nexus.modules.conversation.application.tasks import TaskRepository
from nexus.modules.conversation.infrastructure.repositories import (
    SqlAgentMindRepository,
    SqlAgentReflectionRepository,
    SqlAgentThoughtRepository,
    SqlAutonomyBudgetRepository,
    SqlChatActionRepository,
    SqlConversationRepository,
    SqlConversationStateRepository,
    SqlEvidenceRepository,
    SqlInboundEventRepository,
    SqlMessageRepository,
    SqlNudgeLedger,
    SqlOutboxRepository,
    SqlPreferenceRepository,
)
from nexus.modules.conversation.infrastructure.social import SqlSocialRepository
from nexus.modules.conversation.infrastructure.task_queue import SqlTaskRepository


class SqlAlchemyUnitOfWork:
    """把仓储绑定到同一个 ``AsyncSession``。"""

    inbound_events: InboundEventRepository
    conversations: ConversationRepository
    messages: MessageRepository
    states: ConversationStateRepository
    budgets: AutonomyBudgetRepository
    actions: ChatActionRepository
    evidence: EvidenceRepository
    outbox: OutboxRepository
    mind: AgentMindRepository
    thoughts: AgentThoughtRepository
    reflections: AgentReflectionRepository
    nudges: NudgeLedger
    preferences: PreferenceRepository
    social: SocialRepository
    tasks: TaskRepository

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._session: AsyncSession | None = None
        self._committed = False

    async def __aenter__(self) -> Self:
        session = self._session_factory()
        self._session = session
        self._committed = False
        self.inbound_events = SqlInboundEventRepository(session)
        self.conversations = SqlConversationRepository(session)
        self.messages = SqlMessageRepository(session)
        self.states = SqlConversationStateRepository(session)
        self.budgets = SqlAutonomyBudgetRepository(session)
        self.actions = SqlChatActionRepository(session)
        self.evidence = SqlEvidenceRepository(session)
        self.outbox = SqlOutboxRepository(session)
        self.mind = SqlAgentMindRepository(session)
        self.thoughts = SqlAgentThoughtRepository(session)
        self.reflections = SqlAgentReflectionRepository(session)
        self.nudges = SqlNudgeLedger(session)
        self.preferences = SqlPreferenceRepository(session)
        self.social = SqlSocialRepository(session)
        self.tasks = SqlTaskRepository(session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        session = self._session
        if session is None:
            return
        try:
            if not self._committed:
                await session.rollback()
        finally:
            await session.close()
            self._session = None

    async def commit(self) -> None:
        await self._require_session().commit()
        self._committed = True

    async def rollback(self) -> None:
        await self._require_session().rollback()

    def _require_session(self) -> AsyncSession:
        if self._session is None:
            raise RuntimeError("UnitOfWork 必须在 async with 语句内使用")
        return self._session
