"""FastAPI 应用工厂。

以工厂形式暴露，供 ``uvicorn nexus.bootstrap.api:create_app --factory`` 使用，
避免 import 时就建立数据库连接。

应用生命周期内跑两个后台任务：

* **outbox relay**：把 ``response.ready`` 推送到 Redis Streams；
* **auto reply worker**：轮询 ``messages`` 表里尚未决策的入站消息，
  逐条走「参与决策 → 生成 → 输出门禁」。

选择在进程内跑而不是独立 worker，理由：

* 当前是单实例单机部署，多一个进程就多一套启停与监控；
* relay 的语义是"至少一次"，消费端必须幂等，
  进程内跑和独立跑在这点上没有区别；
* 关停时必须优雅退出，否则最后一批未投递的事件要等到下次启动。

代价：两个后台任务与 HTTP 共享事件循环，一批投递卡住会拖慢请求。
``batch_size`` 默认 100、auto reply 一次只处理一条，单批都是纯 IO，
实测可接受；若将来 outbox 堆积，应该拆成独立 worker（见 TD-7）。
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
from collections.abc import AsyncIterator
from dataclasses import asdict

import structlog
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from nexus import __version__
from nexus.bootstrap.container import Container, build_container, load_sticker_labels
from nexus.bootstrap.media import build_media_router
from nexus.bootstrap.observability import ObservabilityService
from nexus.bootstrap.observability import build_router as build_observability_router
from nexus.modules.access.interface.http import AccessApi
from nexus.modules.access.interface.http import build_router as build_access_router
from nexus.modules.conversation.application.sticker_sync import sync_panel_stickers
from nexus.modules.conversation.interface.http import InternalApi, build_router
from nexus.modules.knowledge.interface.http import ForgetApi
from nexus.modules.knowledge.interface.http import build_router as build_forget_router
from nexus.shared.application.clock import BEIJING
from nexus.shared.infra.logging import configure_logging


def _ambient_quota(container: Container) -> dict[str, int]:
    """自发发言的两层窗口（``ambient_burst`` / ``ambient_window_limit``）。

    自动回复未启用时返回 0：那种情况下这些数根本不会被用到，
    写默认值会让人以为"它在按这个数限流"。
    """
    quota = None if container.auto_reply_config is None else container.auto_reply_config.quota
    if quota is None:
        return {
            "burst": 0,
            "burst_window_seconds": 0,
            "window_limit": 0,
            "window_minutes": 0,
        }
    return {
        "burst": quota.ambient_burst,
        "burst_window_seconds": quota.ambient_burst_window_seconds,
        "window_limit": quota.ambient_window_limit,
        "window_minutes": quota.ambient_window_minutes,
    }


def create_app(
    container: Container | None = None,
    *,
    enable_relay: bool = True,
    enable_auto_reply: bool = True,
) -> FastAPI:
    """``enable_relay=False`` / ``enable_auto_reply=False`` 供测试使用：
    ASGITransport 本就不会触发 lifespan，但显式关掉比依赖这个实现细节更清楚。"""
    app_container = container or build_container()
    # 日志落盘。放在这里而不是 ``__main__``：uvicorn 以 ``--factory`` 直接调
    # ``create_app``，没有别的入口能保证执行到。注意测试也会走这里，文件
    # handler 因此自己判断"测试进程不落盘"（见 ``logging._under_test``）。
    configure_logging(app_container.settings.log_level, app_container.settings.log_json)
    if app_container.settings.owner_channel_user_id and app_container.access_service is None:
        raise ValueError("配置创造者后必须装配 AccessService")
    log = structlog.get_logger(__name__)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        stop = asyncio.Event()
        tasks: list[asyncio.Task[None]] = []

        if app_container.access_service is not None:
            await app_container.access_service.bootstrap(
                tenant_id=app_container.settings.channel_tenant_id,
                channel_instance_id=app_container.settings.channel_instance_id,
            )

        # 表情架同步：检索是 ``embeddings JOIN agent_stickers``，架子上没有行
        # 时候选恒为空、每一轮都静默退回"全目录清单"。所以必须在这里显式做一次，
        # 并在日志里留下条数——否则"V2 装了但没生效"是查不出来的。
        if app_container.sticker_shelf is not None:
            try:
                labels = load_sticker_labels(app_container.settings.sticker_catalog_file)
                synced = await sync_panel_stickers(
                    writer=app_container.sticker_shelf,
                    retriever=app_container.sticker_shelf,
                    labels=labels,
                    tenant_id=app_container.settings.channel_tenant_id,
                    channel_instance_id=app_container.settings.channel_instance_id,
                    now=app_container.clock.now(),
                )
                log.info("app.sticker_shelf_synced", count=synced)
            except Exception as exc:  # 增强项：同步失败不该拦住服务启动
                log.warning("app.sticker_shelf_sync_failed", error_type=type(exc).__name__)

        # 标签文件变了就重新同步表情架（不用重启）。没它的话"通道补完标 → 平台仍
        # 看不到"要等到下次重启，等于把自动化又变成了手动。
        if app_container.sticker_sync is not None:
            tasks.append(
                asyncio.create_task(
                    app_container.sticker_sync.run_forever(
                        interval_seconds=60.0,
                        stop=stop,
                    ),
                    name="sticker-shelf-sync",
                )
            )
            log.info("app.sticker_sync_started")

        if enable_relay:
            tasks.append(
                asyncio.create_task(
                    app_container.outbox_relay.run_forever(
                        interval_seconds=app_container.settings.outbox_poll_interval_seconds,
                        stop=stop,
                    ),
                    name="outbox-relay",
                )
            )
            log.info("app.relay_started")

        worker = app_container.auto_reply_worker
        scheduler = app_container.task_scheduler
        if enable_auto_reply and scheduler is not None:
            tasks.append(
                asyncio.create_task(
                    scheduler.run_forever(stop=stop),
                    name="conversation-task-scheduler",
                )
            )
            log.info("app.conversation_task_scheduler_started")
        elif enable_auto_reply and worker is not None:
            tasks.append(
                asyncio.create_task(
                    worker.run_forever(
                        interval_seconds=app_container.settings.auto_reply_interval_seconds,
                        stop=stop,
                    ),
                    name="auto-reply",
                )
            )
            log.info("app.auto_reply_started")
        elif enable_auto_reply:
            log.warning("app.auto_reply_disabled", reason="未配置 NEXUS_AGENT_CHANNEL_USER_ID")

        try:
            yield
        finally:
            stop.set()
            for task in tasks:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if tasks:
                log.info("app.background_stopped", count=len(tasks))
            await app_container.aclose()

    app = FastAPI(title="nexus", version=__version__, lifespan=lifespan)

    @app.middleware("http")
    async def authenticate_internal_api(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        token = app_container.settings.internal_api_token
        if request.url.path.startswith("/internal/tasks/") and not token:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": {
                        "code": "internal_token_missing",
                        "message": "任务恢复接口需要配置内部 API token",
                    }
                },
            )
        if request.url.path == "/internal/access/policy" and not token:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": {
                        "code": "internal_token_missing",
                        "message": "策略接口未启用",
                    }
                },
            )
        if request.url.path == "/internal/responses/preflight" and not token:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": {
                        "code": "internal_token_missing",
                        "message": "响应来源校验需要配置内部 API token",
                    }
                },
            )
        if request.url.path.startswith("/internal/") and token:
            scheme, separator, supplied = request.headers.get("authorization", "").partition(" ")
            if (
                not separator
                or scheme.casefold() != "bearer"
                or not hmac.compare_digest(supplied, token)
            ):
                return JSONResponse(
                    status_code=401,
                    content={
                        "detail": {"code": "unauthorized", "message": "需要有效的内部 API token"}
                    },
                )
        return await call_next(request)

    app.include_router(
        build_router(
            InternalApi(
                receive_event=app_container.receive_event_handler,
                produce_response=app_container.produce_response_handler,
                ensure_conversation=app_container.ensure_conversation,
                clock=app_container.clock,
                task_queue=app_container.task_queue,
                response_source_is_valid=app_container.response_source_is_valid,
                response_source_fence_required=(
                    app_container.settings.memory_corrections_enabled
                    or app_container.settings.memory_privacy_controls_enabled
                ),
            )
        ),
        prefix="/internal",
    )

    app.include_router(
        build_forget_router(ForgetApi(executor=app_container.forget_executor)),
        prefix="/internal",
    )
    app.include_router(
        build_media_router(
            app_container.image_store,
            clock=app_container.clock,
            access=app_container.access_service,
            tenant_id=app_container.settings.channel_tenant_id,
            channel_instance_id=app_container.settings.channel_instance_id,
            token_configured=bool(app_container.settings.internal_api_token),
        ),
        prefix="/internal",
    )
    app.include_router(
        build_observability_router(
            ObservabilityService(
                session_factory=app_container.session_factory,
                monthly_budget_micro_usd=app_container.settings.monthly_budget_micro_usd,
                llm_call_ledger_enabled=app_container.settings.llm_call_ledger_enabled,
                redis=app_container.redis,
                sticker_channel_instance_id=app_container.settings.channel_instance_id,
            )
        ),
        prefix="/internal",
    )
    if app_container.access_service is not None:
        app.include_router(
            build_access_router(AccessApi(service=app_container.access_service)),
            prefix="/internal/access",
        )

    @app.get("/health", tags=["ops"])
    async def health() -> dict[str, object]:
        vision_enabled = app_container.settings.vision_enabled
        vision_model_ready = app_container.settings.llm_model == "deepseek-flash"
        vision_store_ready = app_container.image_store is not None
        vision_ready = (
            vision_enabled and vision_model_ready and vision_store_ready and app_container.llm_ready
        )
        return {
            "status": "ok",
            "version": __version__,
            "llm_ready": app_container.llm_ready,
            "vision": {
                "enabled": vision_enabled,
                "ready": vision_ready,
                "status": "ready"
                if vision_ready
                else "disabled"
                if not vision_enabled
                else "not_ready",
                "image_transfer_to_model_enabled": vision_enabled,
                "image_store_ready": vision_store_ready,
                "vision_model_compatible": vision_model_ready,
            },
            "relay_enabled": enable_relay,
            "auto_reply_ready": enable_auto_reply
            and (
                app_container.task_scheduler is not None
                or app_container.auto_reply_worker is not None
            ),
            "conversation_task_scheduler_enabled": app_container.task_scheduler is not None,
            "recall_ready": app_container.episodic_recall.enabled,
            "forget_gate_ready": app_container.forget_gate is not None,
            "monthly_budget_micro_usd": app_container.settings.monthly_budget_micro_usd,
            # W2 发送护栏：能一眼看出"它现在被限额还是被作息拦着"
            "send_quota": {
                "direct_hourly": app_container.settings.send_quota_direct_hourly,
                "direct_daily": app_container.settings.send_quota_direct_daily,
                "group_hourly": app_container.settings.send_quota_group_hourly,
                "group_daily": app_container.settings.send_quota_group_daily,
                "proactive_daily": app_container.settings.send_quota_proactive_daily,
                "proactive_gap_minutes": app_container.settings.send_quota_proactive_gap_minutes,
            },
            # 自发发言的短/中窗口（`SendKind.AMBIENT`）。刻意不放进 `send_quota`：
            # 那一组是"这个会话一共能说多少"，这一组是"这一分钟能说几句"，
            # 排查时看成同一个数就会得出相反结论（一个要调大、一个要调小）。
            "ambient_quota": _ambient_quota(app_container),
            # 真 @ 人的总开关。这一项最容易被"以为开了其实没开"坑：
            # 配置项名写错、或者改了 .env 没重启，症状都是"她 @ 不出来"而日志干净。
            # 放在 /health 里，一眼可查。
            "mention": {
                "enabled": bool(
                    app_container.auto_reply_config is not None
                    and app_container.auto_reply_config.mention_enabled
                ),
            },
            "quiet_hours": [
                app_container.settings.quiet_hours_start,
                app_container.settings.quiet_hours_end,
            ],
            "business_timezone": BEIJING.key,
            "message_merge": {
                "quiet_seconds": app_container.settings.auto_reply_merge_quiet_seconds,
                "max_wait_seconds": app_container.settings.auto_reply_merge_max_wait_seconds,
                "max_messages": app_container.settings.auto_reply_merge_max_messages,
            },
            # 主动接话（群聊）。默认关闭，开放前必须跑过 calibrate_interest
            "interest": {
                "open": app_container.settings.interest_open,
                "threshold": app_container.settings.interest_threshold,
                # 影子模式必须一眼可见：排查"她明明命中了怎么没说话"时
                # 第一个要看的就是它。
                "shadow": app_container.settings.interest_shadow,
                "alive_minutes": app_container.settings.interest_alive_minutes,
                "proactive_max_chars": app_container.settings.proactive_group_max_chars,
                "proactive_global_daily": app_container.settings.send_quota_proactive_global_daily,
            },
            # 她自己的口味：关掉这个她的回复会变得没有主见（"都行"）。
            "preferences": {
                "enabled": app_container.settings.preference_enabled,
                "file": app_container.settings.preference_file,
                "learn": app_container.settings.preference_learn_enabled,
            },
            # 语音回复：这一侧只管"要不要用语音说"，合成与发送在通道。
            # 排查"她说好了发语音怎么还是文字"时先看 enabled 与概率。
            "voice_out": {
                "enabled": app_container.settings.voice_out_enabled,
                "fast_reply_enabled": bool(
                    app_container.auto_reply_config is not None
                    and app_container.auto_reply_config.voice_fast_reply_enabled
                ),
                "probability_percent": app_container.settings.voice_out_probability_percent,
                "quiet_hours_enabled": app_container.settings.voice_out_quiet_hours_enabled,
                "min_chars": app_container.settings.voice_out_min_chars,
                "max_chars": app_container.settings.voice_out_max_chars,
            },
            # 心智状态总开关。放在 /health 里是为了能一眼确认"她到底有没有状态"——
            # 排查"回复怎么突然变冷了"时第一个要问的就是这个。
            "mind_enabled": app_container.settings.mind_enabled,
            "access": asdict(
                await app_container.access_service.health(
                    tenant_id=app_container.settings.channel_tenant_id,
                    channel_instance_id=app_container.settings.channel_instance_id,
                )
            )
            if (
                app_container.access_service is not None
                and app_container.settings.internal_api_token
            )
            else {
                "enabled": False,
                "owner_bound": False,
                "allow_count": 0,
                "deny_count": 0,
                "pending_commands": 0,
            },
        }

    return app
