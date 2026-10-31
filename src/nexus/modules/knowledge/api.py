"""knowledge 模块的唯一对外出口。

会话模块需要两件能力：把对方画像拼进 Prompt（``describe``）、把这次对话里的
事实记下来（``observe``）。它不该知道身份解析、事实账本、候选表这些内部结构，
所以这里只导出门面 ``ConversationMemory`` 与一个组合根用的构造函数。
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.knowledge.application.conversation_memory import ConversationMemory
from nexus.modules.knowledge.application.extract_memory import (
    ExtractionOutcome,
    MemoryExtractor,
)
from nexus.modules.knowledge.application.ports import FactRepository, IdentityResolver
from nexus.modules.knowledge.infrastructure.repositories import (
    SqlFactRepository,
    SqlMemoryCandidateRepository,
)
from nexus.shared.application.llm import LlmProvider

__all__ = [
    "ConversationMemory",
    "ExtractionOutcome",
    "build_conversation_memory",
]


def build_conversation_memory(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    identity: IdentityResolver,
    llm: LlmProvider | None,
    model: str = "deepseek-flash",
    extractor_enabled: bool = True,
) -> ConversationMemory:
    """装配记忆门面。

    ``llm is None`` 或 ``extractor_enabled=False`` 时只做读取（``describe``），
    不建抽取器——"只想看画像不想花钱"是合理用法。
    """
    facts: FactRepository = SqlFactRepository(session_factory)

    extractor: MemoryExtractor | None = None
    if llm is not None and extractor_enabled:
        extractor = MemoryExtractor(
            llm=llm,
            identity=identity,
            facts=facts,
            candidates=SqlMemoryCandidateRepository(session_factory),
            model=model,
        )
    return ConversationMemory(identity=identity, facts=facts, extractor=extractor)
