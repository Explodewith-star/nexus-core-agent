from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import cast

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from nexus.bootstrap.api import create_app
from nexus.bootstrap.container import build_container
from nexus.modules.conversation.application.auto_reply import AutoReplyWorker
from nexus.modules.conversation.application.task_scheduler import PersistentTaskScheduler
from nexus.modules.conversation.infrastructure.knowledge import SqlAgentKnowledgeRepository
from nexus.modules.conversation.infrastructure.recall import SqlEpisodicRecall
from nexus.modules.knowledge.infrastructure.repositories import SqlForgetStore
from nexus.shared.application.clock import Clock
from nexus.shared.application.embedding_cache import CachingEmbeddingProvider
from nexus.shared.application.llm import LlmProvider, LlmRequest, LlmResponse, LlmUsage
from nexus.shared.application.pricing import ModelPricing
from nexus.shared.application.tracing import Tracer
from nexus.shared.infra.config import Settings
from nexus.shared.infra.llm_tracing import LlmCallLedger, TracedLlmProvider
from nexus.shared.infra.model_call_tracing import (
    TracedEmbeddingProvider,
    TracedRerankerProvider,
)


@pytest.mark.parametrize(
    ("auto_reply_enabled", "agent_channel_user_id"),
    [(False, "agent"), (True, "")],
)
def test_persistent_tasks_require_auto_reply_and_agent_identity(
    auto_reply_enabled: bool,
    agent_channel_user_id: str,
) -> None:
    with pytest.raises(ValidationError, match="NEXUS_CONVERSATION_TASKS_ENABLED"):
        Settings(
            _env_file=None,
            auto_reply_enabled=auto_reply_enabled,
            agent_channel_user_id=agent_channel_user_id,
            conversation_tasks_enabled=True,
        )


class Llm:
    async def complete(self, request: LlmRequest) -> LlmResponse:
        return LlmResponse(text="unused", model=request.model, usage=LlmUsage())


def test_container_uses_configured_deepseek_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    endpoint = "http://127.0.0.1:18101"

    def provider(api_key: str, *, base_url: str, default_model: str, tracer: Tracer) -> Llm:
        assert base_url == endpoint
        return Llm()

    monkeypatch.setattr("nexus.bootstrap.container.DeepSeekProvider", provider)
    build_container(
        Settings(_env_file=None, deepseek_api_key="fixture", deepseek_base_url=endpoint)
    )


async def test_composition_root_observes_each_model_purpose_without_external_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    purposes: list[str] = []
    raw = Llm()

    class Provider(TracedLlmProvider):
        def __init__(
            self,
            inner: LlmProvider,
            tracer: Tracer,
            clock: Clock,
            *,
            purpose: str,
            pricing_table: dict[str, ModelPricing] | None = None,
            provider_name: str = "deepseek",
            ledger: LlmCallLedger | None = None,
        ) -> None:
            assert inner is raw
            purposes.append(purpose)
            super().__init__(
                inner,
                tracer,
                clock,
                purpose=purpose,
                pricing_table=pricing_table,
                provider_name=provider_name,
                ledger=ledger,
            )

    monkeypatch.setattr("nexus.bootstrap.container.TracedLlmProvider", Provider)
    container = build_container(
        Settings(
            _env_file=None,
            internal_api_token="x" * 32,
            agent_channel_user_id="agent",
            owner_channel_user_id="owner",
            auto_reply_enabled=True,
            mind_enabled=True,
            claim_check_enabled=True,
            forget_gate_enabled=True,
            preference_enabled=False,
            # 这两项默认是关的（要单独灰度）。本用例断言的是"装配后每个用途都带
            # tracer"，所以必须显式打开它们——否则用例会跟着本地环境变量飘，
            # 在干净环境里少两个 purpose 而在开发机上又变绿。
            episode_memory_enabled=True,
            contextual_nudge_enabled=True,
        ),
        llm=raw,
    )
    try:
        assert sorted(purposes) == sorted(
            [
                "reply_generation",
                "claim_verification",
                "memory_extraction",
                "episode_classification",
                "forget_intent",
                "reflection",
                "admin_intent",
                # 拍一拍的模板表达（W6 引入，旧断言漏了这一条）。
                "nudge_expression",
                # 回复前的共情评估（默认开启）：每条消息多一次短调用。
                "empathy",
            ]
        )
        assert container.auto_reply_worker is not None
        assert container.task_scheduler is None
    finally:
        await container.aclose()


async def test_task_scheduler_is_composed_only_when_explicitly_enabled() -> None:
    container = build_container(
        Settings(
            _env_file=None,
            agent_channel_user_id="agent",
            auto_reply_enabled=True,
            conversation_tasks_enabled=True,
            preference_enabled=False,
        ),
        llm=Llm(),
    )
    try:
        assert container.auto_reply_worker is not None
        assert container.task_scheduler is not None
        assert container.receive_event_handler._tasks_enabled is True
    finally:
        await container.aclose()


async def test_conversation_segments_flag_is_wired_to_receive_and_defaults_off() -> None:
    disabled = build_container(Settings(_env_file=None), llm=Llm())
    enabled = build_container(
        Settings(_env_file=None, conversation_segments_enabled=True), llm=Llm()
    )
    try:
        assert not disabled.receive_event_handler._conversation_segments_enabled
        assert enabled.receive_event_handler._conversation_segments_enabled
    finally:
        await disabled.aclose()
        await enabled.aclose()


async def test_container_wires_transactional_forget_source_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = cast(AsyncSession, object())
    calls: list[str] = []

    async def messages(
        transaction: AsyncSession, tenant: str, sources: tuple[str, ...], reason: str
    ) -> None:
        assert (transaction, tenant, sources, reason) == (session, "tenant", ("m1",), "forgotten")
        calls.append("messages")

    async def teaching(transaction: AsyncSession, tenant: str, sources: tuple[str, ...]) -> None:
        assert (transaction, tenant, sources) == (session, "tenant", ("m1",))
        calls.append("teaching")

    monkeypatch.setattr(SqlEpisodicRecall, "fence_memory_sources", staticmethod(messages))
    monkeypatch.setattr(SqlAgentKnowledgeRepository, "fence_sources", staticmethod(teaching))
    container = build_container(Settings(_env_file=None), llm=Llm())
    try:
        store = container.forget_executor._store
        assert isinstance(store, SqlForgetStore)
        assert store._source_fence is not None
        await store._source_fence(session, "tenant", ("m1",))
        assert calls == ["messages", "teaching"]
    finally:
        await container.aclose()


async def test_memory_tools_assemble_only_when_explicitly_enabled() -> None:
    """G1 工具的装配开关。

    默认关——关掉时她走纯注入路径，回复与引入前逐字一致（这是回滚开关）。
    打开时必须有循环 + 执行器，否则开关就是个装饰。
    """
    enabled = build_container(
        Settings(
            _env_file=None,
            agent_channel_user_id="agent",
            auto_reply_enabled=True,
            memory_tools_enabled=True,
            preference_enabled=False,
        ),
        llm=Llm(),
    )
    disabled = build_container(
        Settings(
            _env_file=None,
            agent_channel_user_id="agent",
            auto_reply_enabled=True,
            memory_tools_enabled=False,
            preference_enabled=False,
        ),
        llm=Llm(),
    )
    try:
        loop = enabled.memory_agent_loop
        assert loop is not None
        assert loop.enabled is True
        assert disabled.memory_agent_loop is None
        assert enabled.auto_reply_config is not None
        assert enabled.auto_reply_config.memory_tools_enabled is True
        assert disabled.auto_reply_config is not None
        assert disabled.auto_reply_config.memory_tools_enabled is False
    finally:
        await enabled.aclose()
        await disabled.aclose()


async def test_container_traces_cached_embedding_and_rerank_providers() -> None:
    container = build_container(
        Settings(
            _env_file=None,
            agent_channel_user_id="agent",
            siliconflow_api_key="synthetic-key",
            llm_call_ledger_enabled=True,
        ),
        llm=Llm(),
    )
    try:
        embedding = container.episodic_recall._embedding
        reranker = container.episodic_recall._reranker
        assert isinstance(embedding, CachingEmbeddingProvider)
        assert isinstance(embedding._inner, TracedEmbeddingProvider)
        assert embedding._inner._ledger is not None
        assert isinstance(reranker, TracedRerankerProvider)
        assert reranker._ledger is not None
    finally:
        await container.aclose()


async def test_api_lifespan_runs_scheduler_instead_of_legacy_worker() -> None:
    class BackgroundProbe:
        def __init__(self) -> None:
            self.started = False

        async def run_forever(
            self,
            *,
            stop: asyncio.Event,
            interval_seconds: float | None = None,
        ) -> None:
            assert interval_seconds is None
            self.started = True
            await stop.wait()

    base = build_container(
        Settings(_env_file=None, owner_channel_user_id="", internal_api_token=""),
        llm=Llm(),
    )
    legacy_worker = BackgroundProbe()
    scheduler = BackgroundProbe()
    container = replace(
        base,
        auto_reply_worker=cast(AutoReplyWorker, legacy_worker),
        task_scheduler=cast(PersistentTaskScheduler, scheduler),
        access_service=None,
    )
    app = create_app(container, enable_relay=False)

    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)

    assert scheduler.started
    assert not legacy_worker.started
