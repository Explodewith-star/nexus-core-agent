"""knowledge 模块的唯一对外出口。

会话模块需要两件能力：把对方画像拼进 Prompt（``describe``）、把这次对话里的
事实记下来（``observe``）。它不该知道身份解析、事实账本、候选表这些内部结构，
所以这里只导出门面 ``ConversationMemory`` 与一个组合根用的构造函数。
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.knowledge.application.commitment_memory import CommitmentMemory
from nexus.modules.knowledge.application.conversation_memory import (
    ConversationMemory,
    FactAudience,
    FactSourceConversations,
    FactView,
)
from nexus.modules.knowledge.application.extract_memory import (
    ExtractionOutcome,
    MemoryExtractor,
)
from nexus.modules.knowledge.application.forget import (
    EpisodeForgetter,
    ForgetExecutor,
    ForgetOutcome,
    SubjectForgetter,
    VectorPurger,
)
from nexus.modules.knowledge.application.forget_intent import ForgetIntentGate
from nexus.modules.knowledge.application.ports import (
    CommitmentRepository,
    ForgetRequestLog,
    ForgetStore,
    IdentityResolver,
)
from nexus.modules.knowledge.domain.taxonomy import contains_forbidden as contains_forbidden_text
from nexus.modules.knowledge.domain.taxonomy import redact as redact_memory_text
from nexus.modules.knowledge.infrastructure.repositories import (
    ForgetSourceFence,
    MemorySourceFence,
    RawSourceSuppression,
    SourceLearningGate,
    SqlCommitmentRepository,
    SqlFactRepository,
    SqlForgetRequestLog,
    SqlForgetStore,
    SqlMemoryCandidateRepository,
)
from nexus.shared.application.audit import AuditTrail
from nexus.shared.application.clock import Clock
from nexus.shared.application.llm import LlmProvider

__all__ = [
    "CommitmentMemory",
    "ConversationMemory",
    "ExtractionOutcome",
    "FactAudience",
    "FactView",
    "ForgetExecutor",
    "ForgetIntentGate",
    "ForgetOutcome",
    "build_commitment_memory",
    "build_conversation_memory",
    "build_forget_executor",
    "build_forget_gate",
    "contains_forbidden_text",
    "redact_memory_text",
]


def build_commitment_memory(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    identity: IdentityResolver,
    agent_channel_user_id: str,
    confirmation_ttl_seconds: int = 600,
) -> CommitmentMemory:
    repository: CommitmentRepository = SqlCommitmentRepository(session_factory)
    return CommitmentMemory(
        repository=repository,
        identity=identity,
        agent_channel_user_id=agent_channel_user_id,
        confirmation_ttl_seconds=confirmation_ttl_seconds,
    )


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
    source_fence: ForgetSourceFence,
    episodes: EpisodeForgetter | None = None,
    social: SubjectForgetter | None = None,
    encounters: SubjectForgetter | None = None,
) -> ForgetExecutor:
    """装配遗忘执行器。

    ``vectors`` 由组合根注入会话模块的情节召回仓储——知识模块不 import
    它，只按结构调用（``VectorPurger`` 是结构型 Protocol）。
    ``source_fence`` 必须使用传入的事务写会话侧屏障，失败时连事实删除一起回滚。
    """
    store: ForgetStore = SqlForgetStore(session_factory, source_fence=source_fence)
    requests = SqlForgetRequestLog(session_factory, recover_interrupted=True)
    return ForgetExecutor(
        store=store,
        vectors=vectors,
        requests=requests,
        audit=audit,
        clock=clock,
        episodes=episodes,
        social=social,
        encounters=encounters,
        request_guard=requests.guard,
    )


def build_conversation_memory(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    identity: IdentityResolver,
    llm: LlmProvider | None,
    model: str = "deepseek-flash",
    extractor_enabled: bool = True,
    scoped_names: bool = False,
    source_fence: MemorySourceFence | None = None,
    fact_source_conversations: FactSourceConversations | None = None,
    source_learning_gate: SourceLearningGate | None = None,
    raw_source_suppression: RawSourceSuppression | None = None,
) -> ConversationMemory:
    """装配记忆门面。

    ``llm is None`` 或 ``extractor_enabled=False`` 时只做读取（``describe``），
    不建抽取器——"只想看画像不想花钱"是合理用法。
    """
    facts = SqlFactRepository(
        session_factory, source_fence=source_fence, raw_source_suppression=raw_source_suppression
    )

    extractor: MemoryExtractor | None = None
    if llm is not None and extractor_enabled:
        extractor = MemoryExtractor(
            llm=llm,
            identity=identity,
            facts=facts,
            candidates=SqlMemoryCandidateRepository(
                session_factory,
                source_learning_gate=source_learning_gate,
                raw_source_suppression=raw_source_suppression,
            ),
            model=model,
            scoped_names=scoped_names,
        )
    return ConversationMemory(
        identity=identity,
        facts=facts,
        extractor=extractor,
        scoped_names=scoped_names,
        fact_source_conversations=fact_source_conversations,
        owned_fact_retraction=facts.retract_owned_fact,
    )
