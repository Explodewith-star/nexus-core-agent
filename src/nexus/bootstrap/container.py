"""组合根：所有依赖在这里显式装配，不使用隐式容器。

这里也是唯一允许 import infrastructure 的地方（见 .importlinter 的
``*-infra-bootstrap-only`` 契约）。因此"会话不存在时先建一行"这种
需要直接碰 ORM 的前置动作，必须以可调用对象的形式从这里注入接口层，
而不是让接口层去 import 仓储。
"""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from nexus.bootstrap.access import (
    AccessTargetResolver,
    ChannelContactTargetResolver,
    SqlChatTargetResolver,
)
from nexus.bootstrap.persona import load_persona
from nexus.bootstrap.preferences import load_preferences
from nexus.modules.access.api import AccessAdminGate
from nexus.modules.access.application.service import AccessService
from nexus.modules.access.infrastructure.uow import SqlAccessUnitOfWork
from nexus.modules.conversation.application.agent_loop import AgentLoopConfig, MemoryAgentLoop
from nexus.modules.conversation.application.auto_reply import (
    AutoReplyConfig,
    AutoReplyWorker,
    MonthlyBudgetExceeded,
    ResponseProducer,
)
from nexus.modules.conversation.application.claim_extraction import ClaimExtractor
from nexus.modules.conversation.application.empathy import EmpathyReader
from nexus.modules.conversation.application.encounters import EncounterTracker
from nexus.modules.conversation.application.episode_memory import EpisodeMemory
from nexus.modules.conversation.application.knowledge import (
    KnowledgeConfig,
    KnowledgeService,
)
from nexus.modules.conversation.application.mind import (
    MindConfig,
    MindService,
    ReflectionConfig,
    ReflectionRunner,
    ReflectionWriter,
)
from nexus.modules.conversation.application.naming import SpeakerNaming
from nexus.modules.conversation.application.nudge import NudgeConfig, NudgeResponder
from nexus.modules.conversation.application.nudge_expression import NudgeExpressionGenerator
from nexus.modules.conversation.application.ports import PendingMessageQuery
from nexus.modules.conversation.application.preference import (
    PreferenceConfig,
    PreferenceService,
)
from nexus.modules.conversation.application.produce_response import ProduceResponseHandler
from nexus.modules.conversation.application.receive_event import ReceiveEventHandler
from nexus.modules.conversation.application.reply import (
    ReplyGenerationConfig,
    ReplyGenerator,
)
from nexus.modules.conversation.application.reply_pipeline import ReplyPipeline
from nexus.modules.conversation.application.task_scheduler import (
    ClaimSource,
    EnhancementTaskWorker,
    PersistentTaskScheduler,
    TaskBoundProducer,
    TaskExecution,
)
from nexus.modules.conversation.application.tasks import TaskQueue
from nexus.modules.conversation.domain.output_policy import OutputPolicy
from nexus.modules.conversation.domain.participation import (
    ParticipationConfig,
    ParticipationPolicy,
)
from nexus.modules.conversation.domain.quiet_hours import QuietHours
from nexus.modules.conversation.domain.send_quota import SendQuotaConfig
from nexus.modules.conversation.domain.voice_policy import VoiceConfig
from nexus.modules.conversation.infrastructure.aliases import SqlPersonAliasRepository
from nexus.modules.conversation.infrastructure.encounters import (
    SqlPersonEncounterForgetter,
    SqlPersonEncounterRepository,
    SqlPersonSummaryRepository,
)
from nexus.modules.conversation.infrastructure.episode_memory import SqlEpisodeStore
from nexus.modules.conversation.infrastructure.knowledge import (
    SqlAgentKnowledgeRepository,
)
from nexus.modules.conversation.infrastructure.memory_tools import SqlMemoryToolRunner
from nexus.modules.conversation.infrastructure.models import (
    ConversationRow,
    EpisodeRow,
    EpisodeSourceRow,
    MessageRow,
)
from nexus.modules.conversation.infrastructure.preference import EmbeddingPreferenceMatcher
from nexus.modules.conversation.infrastructure.recall import SqlEpisodicRecall
from nexus.modules.conversation.infrastructure.repositories import (
    SqlConversationHistoryQuery,
    SqlPendingMessageQuery,
    SqlPersonMessageQuery,
    SqlSendLedgerQuery,
    SqlStickerUsageQuery,
)
from nexus.modules.conversation.infrastructure.social import SqlNamedPeopleQuery, SqlSocialForgetter
from nexus.modules.conversation.infrastructure.task_queue import SqlTaskQueue
from nexus.modules.conversation.infrastructure.task_source import SqlClaimSource
from nexus.modules.conversation.infrastructure.uow import SqlAlchemyUnitOfWork
from nexus.modules.conversation.interface.http import EnsureConversation, ResponseSourceValidity
from nexus.modules.identity.api import build_lookup_display_names, build_resolve_identity
from nexus.modules.knowledge.api import (
    ConversationMemory,
    ForgetExecutor,
    ForgetIntentGate,
    build_commitment_memory,
    build_conversation_memory,
    build_forget_executor,
    build_forget_gate,
    contains_forbidden_text,
)
from nexus.modules.knowledge.infrastructure.models import (
    CommitmentRow,
    FactRecordRow,
    MemoryCandidateRow,
    MemorySourceInvalidationRow,
)
from nexus.shared.application.clock import Clock
from nexus.shared.application.embedding_cache import CachingEmbeddingProvider
from nexus.shared.application.llm import LlmCallError, LlmProvider, LlmRequest, LlmResponse
from nexus.shared.application.media import ImageStore
from nexus.shared.application.tracing import observe_span
from nexus.shared.infra.audit import SqlAuditTrail
from nexus.shared.infra.clock import SystemClock
from nexus.shared.infra.config import Settings, get_settings
from nexus.shared.infra.db import create_engine, create_session_factory
from nexus.shared.infra.embedding_siliconflow import (
    SiliconFlowEmbeddingProvider,
    SiliconFlowRerankerProvider,
)
from nexus.shared.infra.llm_call_ledger import SqlLlmCallLedger
from nexus.shared.infra.llm_deepseek import DeepSeekProvider
from nexus.shared.infra.llm_tracing import TracedLlmProvider
from nexus.shared.infra.media import RedisImageStore
from nexus.shared.infra.model_call_tracing import (
    TracedEmbeddingProvider,
    TracedRerankerProvider,
)
from nexus.shared.infra.outbox import OutboxRelay
from nexus.shared.infra.tracing import LoggingTracer


class _UnconfiguredLlm:
    """未配置 API Key 时的占位。

    真实调用抛 ``LlmCallError``，由 ``ReplyGenerator`` 转成 ``Result``
    的失败分支，最终以 5xx 返回。比启动即崩更好：``/events`` 不依赖
    LLM，仍可正常使用。
    """

    async def complete(self, request: LlmRequest) -> LlmResponse:
        raise LlmCallError("未配置 NEXUS_DEEPSEEK_API_KEY", retryable=False)


@dataclass(frozen=True)
class Container:
    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    redis: Redis
    clock: Clock
    llm: LlmProvider
    llm_ready: bool
    receive_event_handler: ReceiveEventHandler
    produce_response_handler: ProduceResponseHandler
    ensure_conversation: EnsureConversation
    response_source_is_valid: ResponseSourceValidity
    outbox_relay: OutboxRelay
    auto_reply_worker: AutoReplyWorker | None
    """``None`` 表示自动回复未启用（缺 ``agent_channel_user_id`` 或显式关闭）。"""
    conversation_memory: ConversationMemory
    episodic_recall: SqlEpisodicRecall
    forget_executor: ForgetExecutor
    forget_gate: ForgetIntentGate | None
    """``None`` 表示未配置模型或显式关闭；此时只能走 ``POST /internal/forget``。"""
    task_scheduler: PersistentTaskScheduler | None = None
    task_queue: TaskQueue | None = None
    access_service: AccessService | None = None
    image_store: ImageStore | None = None
    memory_agent_loop: MemoryAgentLoop | None = None
    """``None`` = 记忆查询工具未开启（G1）。关掉时回复路径与引入前一致。"""
    auto_reply_config: AutoReplyConfig | None = None
    """``None`` = 自动回复未启用。开关都在这里，便于排查"到底哪一项没开"。"""

    async def aclose(self) -> None:
        """释放连接。重复调用安全。"""
        await self.redis.aclose()
        await self.engine.dispose()


def load_sticker_catalog(path: str) -> tuple[tuple[str, str], ...]:
    """读收藏表情目录（md5 -> 描述）。

    目录是本机私有的（来自用户自己的收藏），所以走配置文件而不是常量。
    读不到/格式错都返回空——**不知道有哪些表情就不会发表情**，
    这比"以为有、结果发错"安全得多。
    """
    if not path:
        return ()
    from pathlib import Path

    file = Path(path)
    if not file.is_file():
        return ()
    try:
        payload = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(payload, dict):
        return ()
    return tuple(
        (str(md5).lower(), str(label).strip())
        for md5, label in payload.items()
        if isinstance(md5, str) and len(md5) == 32 and isinstance(label, str) and label.strip()
    )


def _make_ensure_conversation(
    session_factory: async_sessionmaker[AsyncSession],
) -> EnsureConversation:
    async def ensure_conversation(
        conversation_id: str,
        tenant_id: str,
        workspace_id: str | None,
        channel_type: str,
        channel_instance_id: str,
    ) -> None:
        """幂等：已存在则原样保留，绝不覆盖 state 与预算。"""
        async with session_factory() as session:
            exists = await session.scalar(
                select(ConversationRow.conversation_id).where(
                    ConversationRow.conversation_id == conversation_id
                )
            )
            if exists is not None:
                return
            session.add(
                ConversationRow(
                    conversation_id=conversation_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    channel_type=channel_type,
                    channel_instance_id=channel_instance_id,
                    kind="group",
                    message_count=0,
                    state={},
                    version=0,
                )
            )
            await session.commit()

    return ensure_conversation


def _make_response_source_validity(
    session_factory: async_sessionmaker[AsyncSession],
) -> ResponseSourceValidity:
    async def source_is_valid(
        tenant_id: str,
        conversation_id: str,
        channel_instance_id: str,
        source_message_id: str,
        source_refs: Sequence[str],
    ) -> bool:
        source_ids = {source_message_id}
        fact_ids: set[str] = set()
        episode_ids: set[str] = set()
        commitment_ids: set[str] = set()
        for ref in source_refs:
            prefix, separator, identifier = ref.partition(":")
            if not separator or not identifier:
                return False
            if prefix == "msg":
                source_ids.add(identifier)
            elif prefix == "fact":
                fact_ids.add(identifier)
            elif prefix == "episode":
                episode_ids.add(identifier)
            elif prefix == "commitment":
                commitment_ids.add(identifier)
            else:
                return False

        async with session_factory() as session:
            target_exists = await session.scalar(
                select(MessageRow.message_id)
                .join(
                    ConversationRow,
                    ConversationRow.conversation_id == MessageRow.conversation_id,
                )
                .where(
                    ConversationRow.tenant_id == tenant_id,
                    ConversationRow.conversation_id == conversation_id,
                    ConversationRow.channel_instance_id == channel_instance_id,
                    MessageRow.message_id == source_message_id,
                )
                .limit(1)
            )
            if target_exists is None:
                return False

            if fact_ids:
                facts = (
                    await session.execute(
                        select(FactRecordRow.fact_id, FactRecordRow.source_candidate_id).where(
                            FactRecordRow.tenant_id == tenant_id,
                            FactRecordRow.status == "active",
                            FactRecordRow.fact_id.in_(fact_ids),
                        )
                    )
                ).all()
                if {row.fact_id for row in facts} != fact_ids or any(
                    row.source_candidate_id is None for row in facts
                ):
                    return False
                candidate_ids = {
                    str(row.source_candidate_id)
                    for row in facts
                    if row.source_candidate_id is not None
                }
                if len(candidate_ids) != len(facts):
                    return False
                contributors = (
                    await session.scalars(
                        select(MemoryCandidateRow.source_message_id).where(
                            MemoryCandidateRow.tenant_id == tenant_id,
                            MemoryCandidateRow.validation_status == "accepted",
                            MemoryCandidateRow.source_message_id.is_not(None),
                            or_(
                                MemoryCandidateRow.candidate_id.in_(candidate_ids),
                                MemoryCandidateRow.resulting_fact_id.in_(fact_ids),
                            ),
                        )
                    )
                ).all()
                if not contributors:
                    return False
                source_ids.update(
                    contributor for contributor in contributors if contributor is not None
                )

            if episode_ids:
                episodes = (
                    await session.execute(
                        select(
                            EpisodeRow.episode_id,
                            EpisodeRow.source_message_id,
                            EpisodeRow.context_message_id,
                        ).where(
                            EpisodeRow.tenant_id == tenant_id,
                            EpisodeRow.episode_id.in_(episode_ids),
                        )
                    )
                ).all()
                if {row.episode_id for row in episodes} != episode_ids:
                    return False
                source_ids.update(
                    row.source_message_id for row in episodes if row.source_message_id
                )
                source_ids.update(
                    row.context_message_id for row in episodes if row.context_message_id
                )
                contributing_sources = (
                    await session.scalars(
                        select(EpisodeSourceRow.message_id).where(
                            EpisodeSourceRow.episode_id.in_(episode_ids)
                        )
                    )
                ).all()
                source_ids.update(contributing_sources)

            if commitment_ids:
                commitments = (
                    await session.execute(
                        select(CommitmentRow.commitment_id, CommitmentRow.source_message_id).where(
                            CommitmentRow.tenant_id == tenant_id,
                            CommitmentRow.conversation_id == conversation_id,
                            CommitmentRow.status == "open",
                            CommitmentRow.commitment_id.in_(commitment_ids),
                        )
                    )
                ).all()
                if {row.commitment_id for row in commitments} != commitment_ids:
                    return False
                source_ids.update(row.source_message_id for row in commitments)

            existing_sources = set(
                (
                    await session.scalars(
                        select(MessageRow.message_id)
                        .join(
                            ConversationRow,
                            ConversationRow.conversation_id == MessageRow.conversation_id,
                        )
                        .where(
                            ConversationRow.tenant_id == tenant_id,
                            MessageRow.message_id.in_(source_ids),
                        )
                    )
                ).all()
            )
            if existing_sources != source_ids:
                return False
            invalidated = await session.scalar(
                select(MemorySourceInvalidationRow.source_message_id)
                .where(
                    MemorySourceInvalidationRow.tenant_id == tenant_id,
                    MemorySourceInvalidationRow.source_message_id.in_(source_ids),
                )
                .limit(1)
            )
        return invalidated is None

    return source_is_valid


async def _month_cost(session_factory: async_sessionmaker[AsyncSession]) -> int:
    """本月累计模型成本（微美元）。

    不按租户过滤：当前是单租户部署，所有事件都落在同一个 ``tenant_id`` 上。
    多租户时这里必须改成按租户聚合——否则一个租户的花费会掐掉别人的额度。
    """
    async with session_factory() as session:
        return int(
            (
                await session.execute(
                    text(
                        "SELECT (SELECT coalesce(sum(cost_micro_usd), 0) FROM chat_actions "
                        "WHERE occurred_at >= date_trunc('month', now())) "
                        "+ (SELECT coalesce(sum(cost_micro_usd), 0) FROM episode_usage "
                        "WHERE occurred_at >= date_trunc('month', now()))"
                    )
                )
            ).scalar_one()
        )


def build_container(
    settings: Settings | None = None,
    *,
    clock: Clock | None = None,
    llm: LlmProvider | None = None,
) -> Container:
    """``clock`` 与 ``llm`` 可注入，供集成测试固定时间与替换模型实现。"""
    settings = settings or get_settings()
    if settings.vision_enabled and (
        not settings.internal_api_token
        or not settings.owner_channel_user_id
        or not settings.agent_channel_user_id
        or settings.llm_model != "deepseek-flash"
        or not settings.claim_check_enabled
        or (llm is None and not settings.deepseek_api_key)
    ):
        raise ValueError(
            "图片理解要求内部 token、创造者和 Agent 渠道身份，并使用 deepseek-flash 和陈述核验"
        )

    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    resolved_clock: Clock = clock or SystemClock()
    image_store = (
        RedisImageStore(redis, ttl_seconds=settings.vision_media_ttl_seconds)
        if settings.vision_enabled
        else None
    )

    tracer = LoggingTracer(resolved_clock, log_events=settings.log_span_events)
    configured = settings.deepseek_api_key
    resolved_llm: LlmProvider = (
        llm
        if llm is not None
        else (
            DeepSeekProvider(configured, default_model=settings.llm_model, tracer=tracer)
            if configured
            else _UnconfiguredLlm()
        )
    )
    call_ledger = SqlLlmCallLedger(session_factory) if settings.llm_call_ledger_enabled else None

    def traced_llm(purpose: str) -> LlmProvider:
        if call_ledger is None:
            return TracedLlmProvider(resolved_llm, tracer, resolved_clock, purpose=purpose)
        return TracedLlmProvider(
            resolved_llm, tracer, resolved_clock, purpose=purpose, ledger=call_ledger
        )

    def uow_factory() -> Any:
        return SqlAlchemyUnitOfWork(session_factory)

    def access_uow_factory() -> SqlAccessUnitOfWork:
        return SqlAccessUnitOfWork(session_factory)

    access_service = AccessService(
        access_uow_factory,
        clock=resolved_clock,
        owner_channel_user_id=settings.owner_channel_user_id,
        agent_channel_user_id=settings.agent_channel_user_id,
        legacy_whitelist=settings.legacy_channel_whitelist,
        enabled=bool(settings.internal_api_token),
    )

    # 记忆门面：身份解析来自 identity 模块（只经它的 api），事实存储在本模块。
    # 传入 llm=None 时不建抽取器，只保留读取能力。
    conversation_memory = build_conversation_memory(
        session_factory,
        identity=build_resolve_identity(session_factory),
        llm=traced_llm("memory_extraction") if (bool(configured) or llm is not None) else None,
        model=settings.llm_model,
        extractor_enabled=settings.memory_enabled,
        scoped_names=settings.social_memory_enabled,
        source_fence=SqlEpisodicRecall.fence_memory_sources,
    )
    commitment_memory = build_commitment_memory(
        session_factory,
        identity=build_resolve_identity(session_factory),
        agent_channel_user_id=settings.agent_channel_user_id,
    )

    # 她自己的口味：种子（文件）+ 长出来的（库）。**与用户画像分家**——
    # 画像回答"他是谁"，进证据池；口味回答"我是谁"，永不进证据池。
    #
    # 种子在这里算一次静态文本，之后每轮逐字相同 → 进稳定前缀不破缓存。
    seed_preferences = load_preferences(settings.preference_file)
    seed_preferences_text = "\n".join(item.statement for item in seed_preferences if item.statement)
    preference_service: PreferenceService | None = None

    # 向量能力：Embedding 与 Rerank 走硅基流动（DR-002）。缺 Key 时整块降级为
    # 空实现——召回返回空、索引不写入，对话与记忆抽取照常。不能因为"没有向量
    # Key"就让服务起不来：这两件事的可用性必须解耦。
    #
    # 外面再套一层有界缓存：同一条新消息会被嵌两次（一次当召回查询、一次当待
    # 索引内容），同一个 (模型, 文本) 的向量是确定性的，不该付两次钱。
    embedding_provider = (
        CachingEmbeddingProvider(
            TracedEmbeddingProvider(
                SiliconFlowEmbeddingProvider(
                    settings.siliconflow_api_key,
                    model=settings.embedding_model,
                    base_url=settings.siliconflow_base_url,
                    dimension=settings.embedding_dimension,
                    tracer=tracer,
                ),
                tracer,
                resolved_clock,
                ledger=call_ledger,
            ),
            max_entries=settings.embedding_cache_entries,
        )
        if (settings.recall_enabled or settings.interest_open or settings.preference_enabled)
        and settings.siliconflow_api_key
        else None
    )
    reranker_provider = (
        TracedRerankerProvider(
            SiliconFlowRerankerProvider(
                settings.siliconflow_api_key,
                model=settings.rerank_model,
                base_url=settings.siliconflow_base_url,
                tracer=tracer,
            ),
            tracer,
            resolved_clock,
            ledger=call_ledger,
        )
        if embedding_provider is not None and settings.rerank_enabled
        else None
    )

    async def forget_identity_lookup(
        tenant_id: str, identity_id: str
    ) -> tuple[str, str, str] | None:
        async with session_factory() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT channel_type, channel_instance_id, channel_user_id "
                        "FROM channel_identities WHERE identity_id=:i AND tenant_id=:t"
                    ),
                    {"i": identity_id, "t": tenant_id},
                )
            ).first()
            return (row[0], row[1], row[2]) if row is not None else None

    response_source_is_valid = _make_response_source_validity(session_factory)

    episodic_recall = SqlEpisodicRecall(
        session_factory,
        embedding=embedding_provider,
        reranker=reranker_provider,
        identity_lookup=forget_identity_lookup,
        agent_channel_user_id=settings.agent_channel_user_id,
    )
    episode_memory = EpisodeMemory(
        store=SqlEpisodeStore(
            session_factory,
            embedding=embedding_provider,
            agent_channel_user_id=settings.agent_channel_user_id,
        ),
        identity=build_resolve_identity(session_factory),
        llm=traced_llm("episode_classification") if (bool(configured) or llm is not None) else None,
        model=settings.llm_model,
        agent_channel_user_id=settings.agent_channel_user_id,
    )

    # G1：记忆查询工具。开关关掉时循环不生效（``enabled`` 为 False），
    # 回复路径与引入前逐字一致。
    person_encounters = SqlPersonEncounterRepository(
        session_factory,
        display_names=build_lookup_display_names(session_factory),
    )
    person_aliases = SqlPersonAliasRepository(session_factory)
    memory_agent_loop: MemoryAgentLoop | None = None
    if settings.memory_tools_enabled and settings.agent_channel_user_id:
        memory_agent_loop = MemoryAgentLoop(
            llm=traced_llm("reply_generation_tools"),
            runner=SqlMemoryToolRunner(
                encounters=person_encounters,
                aliases=person_aliases,
                knowledge=SqlAgentKnowledgeRepository(session_factory),
                memory=conversation_memory,
                recall=episodic_recall,
                commitments=commitment_memory,
                agent_id=settings.agent_channel_user_id or "",
            ),
            config=AgentLoopConfig(enabled=True),
            tracer=tracer,
        )

    # 拟人延迟的区间：**只在这里读一次**，然后同时喂给
    # ① ``ReplyPipeline``（真正执行 sleep，且只在"确定要说话"之后）
    # ② ``AutoReplyConfig``（做 0 <= low <= high 的校验）。
    # 两处各读一份 settings 是最容易漂的那种"两个真相"。
    think_delay_range = (
        settings.auto_reply_think_delay_min_seconds,
        settings.auto_reply_think_delay_max_seconds,
    )

    async def think_delay() -> None:
        """看到消息、读一下、想一下——**只在确定要开口时**付这段延迟。

        模拟的是"回应时机的不均匀"，而机器在这件事上稳定得可怕（每次 2~3 秒）。
        放在"决定不接"的路径上毫无意义：没有人能看到那段延迟，它只是占着
        单会话串行 lane（2026-11-20 事故的直接成因）。
        """
        low, high = think_delay_range
        seconds = random.uniform(low, high)  # noqa: S311 - 拟人抖动不需要密码学随机
        if seconds <= 0:
            return
        with observe_span(tracer, "conversation.think_delay"):
            await asyncio.sleep(seconds)

    pipeline = ReplyPipeline(
        participation=ParticipationPolicy(
            ParticipationConfig(
                quiet_hours=QuietHours(
                    start_hour=settings.quiet_hours_start,
                    end_hour=settings.quiet_hours_end,
                ),
                # W4 兴趣阈值：来自 scripts/calibrate_interest.py 的实测分布，
                # 不是拍脑袋。真实画像攒起来之后要重新测一次。
                group_interest_threshold=settings.interest_threshold,
            )
        ),
        generator=ReplyGenerator(
            traced_llm("reply_generation"),
            resolved_clock,
            ReplyGenerationConfig(
                model=settings.llm_model,
                sticker_catalog=load_sticker_catalog(settings.sticker_catalog_file),
            ),
            # 同一张表情的频率要按**真正发出去的时间**算，所以查 outbox。
            # 不传的话会退化成进程内缓存（重启即丢），实测那样同一张会占 4/7。
            sticker_usage=SqlStickerUsageQuery(session_factory),
            agent_loop=memory_agent_loop,
        ),
        output_policy=OutputPolicy(allow_partially_supported=settings.claim_allow_partial),
        think_delay=think_delay,
    )

    # 遗忘执行器：向量清理复用情节召回仓储（它拥有 embeddings 的写路径）。
    # 知识模块只按结构调用，不 import 会话模块——
    # 所以这里能注入，而它俩互不相识。
    forget_executor = build_forget_executor(
        session_factory,
        vectors=episodic_recall,
        audit=SqlAuditTrail(session_factory),
        clock=resolved_clock,
        source_fence=SqlEpisodicRecall.fence_forgotten_sources,
        episodes=episode_memory,
        social=SqlSocialForgetter(session_factory, forget_identity_lookup),
        # 接触时间线（C1）也要一起清：只删事实/情节的话，"最近认识谁"
        # 仍然会把这个人报出来。
        encounters=SqlPersonEncounterForgetter(session_factory, forget_identity_lookup),
    )

    # 会话内遗忘门：先问、后删。模型误判一次就永久丢数据，所以不自动执行。
    # 只有"配置了模型"时才建——意图识别要一次调用，没有模型就识别不了。
    forget_gate = (
        build_forget_gate(
            session_factory,
            llm=traced_llm("forget_intent"),
            identity=build_resolve_identity(session_factory),
            executor=forget_executor,
            model=settings.llm_model,
            confirmation_ttl_seconds=settings.forget_confirmation_ttl_seconds,
        )
        if (bool(configured) or llm is not None) and settings.forget_gate_enabled
        else None
    )

    # 月度成本闸：预算没有后果就只是装饰。查间隔默认 5 分钟——
    # 每条消息都跑一次月度 SUM 等于给每次回复加一次聚合查询。
    budget = MonthlyBudgetExceeded(
        lambda: _month_cost(session_factory),
        limit_micro_usd=settings.monthly_budget_micro_usd,
        interval_seconds=settings.budget_check_interval_seconds,
        clock=resolved_clock,
    )

    if settings.preference_enabled and seed_preferences:
        preference_service = PreferenceService(
            uow_factory,
            seed_preferences,
            EmbeddingPreferenceMatcher(embedding_provider)
            if embedding_provider is not None
            else None,
            resolved_clock,
            PreferenceConfig(
                interest_threshold=settings.interest_threshold,
                weight_threshold=settings.preference_weight_threshold,
                learn_enabled=settings.preference_learn_enabled,
                allow_untracked_learned=not settings.memory_corrections_enabled,
            ),
        )

    produce_handler = ProduceResponseHandler(
        uow_factory=uow_factory,
        clock=resolved_clock,
        pipeline=pipeline,
        claim_extractor=(
            ClaimExtractor(traced_llm("claim_verification"), model=settings.llm_model)
            if settings.claim_check_enabled and (bool(configured) or llm is not None)
            else None
        ),
        # 心智状态：心情随每轮演化、关系按人积累、独白落库。
        # agent_id 用渠道身份（没有就用 "self"）：它只是心情行的主键，
        # 不参与任何身份判定。
        mind=(
            MindService(
                MindConfig(
                    enabled=settings.mind_enabled,
                    agent_id=settings.agent_channel_user_id or "self",
                    utc_offset_hours=settings.mind_utc_offset_hours,
                    allow_untracked_reflections=not settings.memory_corrections_enabled,
                )
            )
            if settings.mind_enabled
            else None
        ),
        preferences=preference_service,
        # 回复前先读一次对方情绪（多一次模型调用）。失败无声：读不出就不注入。
        empathy=(
            EmpathyReader(traced_llm("empathy"), model=settings.llm_model)
            if settings.empathy_enabled and (bool(configured) or llm is not None)
            else None
        ),
        access=access_service if settings.internal_api_token else None,
        social_enabled=settings.social_memory_enabled,
        developer_public=settings.developer_public,
        agent_channel_user_id=settings.agent_channel_user_id,
        tracer=tracer,
        # 语音回复的**决策**（要不要用语音说）在平台侧；合成与发送在通道侧。
        # 关掉时这里传 None，回复与引入前逐字一致。
        voice=(
            VoiceConfig(
                enabled=settings.voice_out_enabled,
                min_chars=settings.voice_out_min_chars,
                max_chars=settings.voice_out_max_chars,
                probability_percent=settings.voice_out_probability_percent,
                quiet_hours=QuietHours(
                    start_hour=settings.quiet_hours_start,
                    end_hour=settings.quiet_hours_end,
                ),
            )
            if settings.voice_out_enabled
            else None
        ),
    )

    # 自动回复要在"知道 Agent 是谁"的前提下才允许启动：否则会把 Agent 自己
    # 发出去的消息当新入站消息再回一遍。这里不抛错——本地只做接入调试时
    # 关掉自动回复是合理用法——但会在 /health 里显式暴露未就绪。
    auto_reply_worker: AutoReplyWorker | None = None
    reflection_runner: ReflectionRunner | None = None
    if settings.mind_enabled and (bool(configured) or llm is not None):
        reflection_runner = ReflectionRunner(
            uow_factory,
            ReflectionWriter(
                traced_llm("reflection"),
                resolved_clock,
                agent_id=settings.agent_channel_user_id or "self",
                utc_offset_hours=settings.mind_utc_offset_hours,
                config=ReflectionConfig(model=settings.llm_model),
            ),
            resolved_clock,
            # 反思输入按人跨会话聚合：用户要求"在 A 群认识的人，B 群和私聊
            # 都该记得"。少了这个参数就只能看当前会话，记忆共享只做了一半。
            person_messages=SqlPersonMessageQuery(session_factory),
        )
    admin_gate = (
        AccessAdminGate(
            access=access_service,
            targets=AccessTargetResolver(
                SqlChatTargetResolver(session_factory),
                ChannelContactTargetResolver(token=settings.internal_api_token),
            ),
            agent_channel_user_id=settings.agent_channel_user_id,
            confirmation_ttl_seconds=settings.admin_confirmation_ttl_seconds,
            llm=traced_llm("admin_intent") if bool(configured) or llm is not None else None,
            model=settings.llm_model,
            natural_language_enabled=settings.admin_nl_enabled,
        )
        if settings.owner_channel_user_id
        else None
    )
    nudge_responder = (
        NudgeResponder(
            uow_factory,
            resolved_clock,
            NudgeConfig(utc_offset_hours=settings.mind_utc_offset_hours),
        )
        if settings.mind_enabled
        else None
    )
    auto_reply_config: AutoReplyConfig | None = None
    if settings.auto_reply_enabled and settings.agent_channel_user_id:
        # 跨会话记忆（C1）：接触时间线。关掉开关时整条链路不装配，
        # 行为与引入前逐字一致（不登记、不渲染）。
        # 读走**投影**（person_summaries，按人聚合），写仍进事件表并在同一处
        # 顺手刷新投影；``NEXUS_PERSON_SUMMARY_PROJECTION=false`` 时读回落到
        # 事件表（等价于引入投影前的现算路径）。
        person_summaries = (
            SqlPersonSummaryRepository(
                session_factory,
                display_names=build_lookup_display_names(session_factory),
            )
            if settings.person_summary_projection
            else None
        )
        encounter_tracker = (
            EncounterTracker(
                person_encounters,
                agent_channel_user_id=settings.agent_channel_user_id or "",
                reader=person_summaries,
                projection=person_summaries,
            )
            if settings.cross_session_memory_enabled and settings.agent_channel_user_id
            else None
        )
        # D1/D2：授知库。开关关掉时整条链路不装配，行为与引入前一致。
        knowledge_service = (
            KnowledgeService(
                SqlAgentKnowledgeRepository(session_factory),
                agent_id=settings.agent_channel_user_id or "",
                forbidden=contains_forbidden_text,
                # F4：教学内容能映射成事务事实时，一并写进画像。
                facts=conversation_memory,
                config=KnowledgeConfig(
                    enabled=True,
                    match_limit=settings.agent_knowledge_match_limit,
                    render_limit=settings.agent_knowledge_render_limit,
                ),
            )
            if settings.agent_knowledge_enabled and settings.agent_channel_user_id
            else None
        )
        auto_reply_config = AutoReplyConfig(
            agent_channel_user_id=settings.agent_channel_user_id,
            contextual_nudge_enabled=settings.contextual_nudge_enabled,
            conversation_segments_enabled=settings.conversation_segments_enabled,
            memory_corrections_enabled=settings.memory_corrections_enabled,
            vision_enabled=settings.vision_enabled,
            vision_max_images=settings.vision_max_images,
            persona=load_persona(settings.agent_persona_file),
            lookback_seconds=settings.auto_reply_lookback_seconds,
            history_limit=settings.auto_reply_history_limit,
            recall_limit=settings.recall_limit,
            max_chars=settings.auto_reply_max_chars,
            group_max_chars=settings.auto_reply_group_max_chars,
            cross_session_days=settings.cross_session_days,
            cross_session_limit=settings.cross_session_limit,
            interest_open=settings.interest_open,
            group_controls_enabled=settings.group_controls_enabled,
            mention_enabled=settings.mention_enabled,
            memory_tools_enabled=settings.memory_tools_enabled,
            interest_shadow=settings.interest_shadow,
            interest_alive_window=timedelta(minutes=settings.interest_alive_minutes),
            interest_alive_min_messages=settings.interest_alive_min_messages,
            proactive_max_chars=settings.proactive_group_max_chars,
            follow_up_enabled=settings.follow_up_enabled,
            preferences=seed_preferences_text,
            quota=SendQuotaConfig(
                direct_hourly=settings.send_quota_direct_hourly,
                direct_daily=settings.send_quota_direct_daily,
                group_hourly=settings.send_quota_group_hourly,
                group_daily=settings.send_quota_group_daily,
                proactive_daily=settings.send_quota_proactive_daily,
                proactive_min_gap_minutes=settings.send_quota_proactive_gap_minutes,
                proactive_global_daily=settings.send_quota_proactive_global_daily,
            ),
            think_delay_seconds=think_delay_range,
            merge_quiet_seconds=settings.auto_reply_merge_quiet_seconds,
            merge_max_wait_seconds=settings.auto_reply_merge_max_wait_seconds,
            merge_max_messages=settings.auto_reply_merge_max_messages,
            reconcile_shadow=settings.reconcile_shadow,
        )

    def build_auto_reply_worker(
        source: PendingMessageQuery,
        producer: ResponseProducer,
        *,
        defer_observations: bool = False,
    ) -> AutoReplyWorker:
        if auto_reply_config is None:
            raise RuntimeError("Auto-reply configuration requires an enabled, identified agent")
        return AutoReplyWorker(
            source=source,
            history=SqlConversationHistoryQuery(session_factory),
            produce=producer,
            clock=resolved_clock,
            tracer=tracer,
            memory=conversation_memory,
            memory_corrector=conversation_memory,
            encounters=encounter_tracker,
            aliases=person_aliases,
            knowledge=knowledge_service,
            image_store=image_store,
            commitments=commitment_memory,
            episodes=episode_memory if settings.episode_memory_enabled else None,
            recall=episodic_recall,
            forget_gate=forget_gate,
            budget=budget,
            send_ledger=SqlSendLedgerQuery(session_factory),
            preferences=preference_service,
            admin_gate=admin_gate,
            reflection=reflection_runner,
            nudge=nudge_responder,
            config=auto_reply_config,
            defer_observations=defer_observations,
            # 群里被问「洋哥是谁」时，按称呼把那个人的画像也带上（P7-R4）。
            named_people=SqlNamedPeopleQuery(session_factory),
            # 群聊历史里用名字而不是「成员N」：编号分得清谁在说，
            # 但分不清"谁是谁"——介绍过的人隔天就认不出来。
            display_names=build_lookup_display_names(session_factory),
            nudge_expression=(
                NudgeExpressionGenerator(traced_llm("nudge_expression"), model=settings.llm_model)
                if settings.contextual_nudge_enabled
                else None
            ),
        )

    if settings.auto_reply_enabled and settings.agent_channel_user_id:
        auto_reply_worker = build_auto_reply_worker(
            SqlPendingMessageQuery(session_factory), produce_handler
        )
    task_scheduler: PersistentTaskScheduler | None = None
    task_queue: TaskQueue | None = None
    if settings.conversation_tasks_enabled:
        if auto_reply_worker is None:
            raise ValueError("Persistent conversation tasks require the auto-reply worker")

        def build_task_worker(
            source: ClaimSource, execution: TaskExecution
        ) -> AutoReplyWorker | EnhancementTaskWorker:
            if execution.head.task.pool == "enhancement":
                observer = build_auto_reply_worker(
                    source,
                    produce_handler,
                    defer_observations=True,
                )
                return EnhancementTaskWorker(
                    source=source,
                    execution=execution,
                    observe=lambda item, include_reflection: observer.observe_persisted_message(
                        item,
                        include_reflection=include_reflection,
                        raise_on_failure=True,
                    ),
                )
            return build_auto_reply_worker(
                source,
                TaskBoundProducer(produce_handler, execution),
                defer_observations=True,
            )

        task_queue = SqlTaskQueue(session_factory)
        task_scheduler = PersistentTaskScheduler(
            queue=task_queue,
            clock=resolved_clock,
            source_factory=lambda lease: SqlClaimSource(session_factory, lease, resolved_clock),
            worker_factory=build_task_worker,
            concurrency=settings.conversation_task_concurrency,
            lease_duration=timedelta(seconds=settings.conversation_task_lease_seconds),
            heartbeat_seconds=settings.conversation_task_heartbeat_seconds,
            idle_seconds=settings.auto_reply_interval_seconds,
        )

    # 月度成本闸：预算没有后果就只是装饰。查间隔默认 5 分钟——
    # 每条消息都跑一次月度 SUM 等于给每次回复加一次聚合查询。
    budget = MonthlyBudgetExceeded(
        lambda: _month_cost(session_factory),
        limit_micro_usd=settings.monthly_budget_micro_usd,
        interval_seconds=settings.budget_check_interval_seconds,
        clock=resolved_clock,
    )
    return Container(
        settings=settings,
        engine=engine,
        session_factory=session_factory,
        redis=redis,
        clock=resolved_clock,
        llm=resolved_llm,
        llm_ready=bool(configured) or llm is not None,
        receive_event_handler=ReceiveEventHandler(
            uow_factory=uow_factory,
            clock=resolved_clock,
            social_enabled=settings.social_memory_enabled,
            agent_channel_user_id=settings.agent_channel_user_id,
            conversation_segments_enabled=settings.conversation_segments_enabled,
            tracer=tracer,
            tasks_enabled=settings.conversation_tasks_enabled,
            task_quiet_seconds=settings.auto_reply_merge_quiet_seconds,
            task_deadline=timedelta(seconds=settings.conversation_task_deadline_seconds),
            task_max_attempts=settings.conversation_task_max_attempts,
            # 认人跟着消息落库走，不跟回复走：今天 1602 条消息里她只回了 106 条，
            # 而介绍恰好落在"没回"或"生成失败"的那一条上。
            naming=SpeakerNaming(
                aliases=person_aliases,
                identities=build_resolve_identity(session_factory),
                agent_channel_user_id=settings.agent_channel_user_id,
            ),
        ),
        produce_response_handler=produce_handler,
        ensure_conversation=_make_ensure_conversation(session_factory),
        response_source_is_valid=response_source_is_valid,
        outbox_relay=OutboxRelay(
            session_factory,
            redis,
            batch_size=settings.outbox_batch_size,
        ),
        auto_reply_worker=auto_reply_worker,
        conversation_memory=conversation_memory,
        episodic_recall=episodic_recall,
        forget_executor=forget_executor,
        forget_gate=forget_gate,
        task_scheduler=task_scheduler,
        task_queue=task_queue,
        access_service=access_service,
        image_store=image_store,
        memory_agent_loop=memory_agent_loop,
        auto_reply_config=auto_reply_config,
    )
