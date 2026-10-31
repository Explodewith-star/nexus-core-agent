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
from nexus.modules.knowledge.application.forget import (
    ForgetExecutor,
    ForgetOutcome,
    VectorPurger,
)
from nexus.modules.knowledge.application.forget_intent import ForgetIntentGate
from nexus.modules.knowledge.application.ports import (
    FactRepository,
    ForgetRequestLog,
    ForgetStore,
    IdentityResolver,
)
from nexus.modules.knowledge.infrastructure.repositories import (
    SqlFactRepository,
    SqlForgetRequestLog,
    SqlForgetStore,
    SqlMemoryCandidateRepository,
)
from nexus.shared.application.audit import AuditTrail
from nexus.shared.application.clock import Clock
from nexus.shared.application.llm import LlmProvider

__all__ = [
    "ConversationMemory",
    "ExtractionOutcome",
    "ForgetExecutor",
    "ForgetIntentGate",
    "ForgetOutcome",
    "build_conversation_memory",
    "build_forget_executor",
    "build_forget_gate",
]


def build_forget_gate(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    llm: LlmProvider,
    identity: IdentityResolver,
    executor: ForgetExecutor,
    model: str,
    confirmation_ttl_seconds: int = 900,
    enabled: bool = True,
) -> ForgetIntentGate:
    """装配会话内遗忘门。

    只经 ``session_factory`` 拿请求日志：确认态必须落库而不是放进程内存，
    否则进程重启后用户回"确认"会被当成普通消息。
    """
    requests: ForgetRequestLog = SqlForgetRequestLog(session_factory)
    return ForgetIntentGate(
        llm=llm,
        identity=identity,
        requests=requests,
        executor=executor,
        model=model,
        confirmation_ttl_seconds=confirmation_ttl_seconds,
        enabled=enabled,
    )


def build_forget_executor(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    vectors: VectorPurger | None,
    audit: AuditTrail,
    clock: Clock,
) -> ForgetExecutor:
    """装配遗忘执行器。

    ``vectors`` 由组合根注入会话模块的情节召回仓储——知识模块不 import
    它，只按结构调用（``VectorPurger`` 是结构型 Protocol）。
    """
    store: ForgetStore = SqlForgetStore(session_factory)
    requests: ForgetRequestLog = SqlForgetRequestLog(session_factory)
    return ForgetExecutor(
        store=store,
        vectors=vectors,
        requests=requests,
        audit=audit,
        clock=clock,
    )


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
