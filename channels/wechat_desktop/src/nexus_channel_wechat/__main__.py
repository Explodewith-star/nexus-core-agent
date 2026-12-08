"""入口：``python -m nexus_channel_wechat``。

两个方向同时跑：

* **入站**（主线程）：采集微信消息 → 映射 → POST 到平台 ``/internal/events``
* **出站**（后台线程）：订阅 Redis Stream → 解析 ``response.ready`` → 发送

出站放在后台线程而非主线程：入站轮询周期（默认 2s）比出站阻塞读
（默认 1s）长，反向会让出站被入站节奏拖住。两个方向都只做 I/O，
共用一个进程足够，拆进程等真正需要故障隔离时再说。

Redis 不可用时只告警、不禁用整条通道——入站仍然有价值。

环境变量见 README。当前阶段默认 **dry 发送 + 只读**。
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any

import redis
from dotenv import load_dotenv
from redis import Redis

from nexus_channel_wechat.agent import ChannelAgent
from nexus_channel_wechat.breaker import CircuitBreaker
from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.consumer import ResponseConsumer
from nexus_channel_wechat.contact_lookup import ContactLookupServer
from nexus_channel_wechat.local_images import LocalImageReader
from nexus_channel_wechat.local_stickers import LocalStickerReader
from nexus_channel_wechat.local_videos import LocalVideoThumbnailReader
from nexus_channel_wechat.media import ImageEventMapper
from nexus_channel_wechat.media_codec import ImageDecodeError, check_decoder
from nexus_channel_wechat.media_keys import KeyScope, MediaKeyError, MediaKeyStore
from nexus_channel_wechat.media_setup import initialize_current_client, running_client_identity
from nexus_channel_wechat.messages import MessageSource
from nexus_channel_wechat.policy import PolicyRefresher
from nexus_channel_wechat.preflight import run_preflight
from nexus_channel_wechat.qwen_clone_tts import QwenCloneTts
from nexus_channel_wechat.response_preflight import HttpResponseSourcePreflight
from nexus_channel_wechat.sender import OutboundSender, UiaSender, build_sender
from nexus_channel_wechat.sink import EventSink, HttpSink, StdoutSink
from nexus_channel_wechat.source import FixtureSource, WechatDbSource, load_wechatauto
from nexus_channel_wechat.sticker_labeling import needs_label
from nexus_channel_wechat.sticker_refresh import StickerCatalogRefresher, label_missing
from nexus_channel_wechat.stickers import build_catalog, favorite_md5s, load_labels
from nexus_channel_wechat.tts import TtsError
from nexus_channel_wechat.tts_provider import build_tts, voice_description
from nexus_channel_wechat.voice_pilot import PilotWindow, VoicePilot

if TYPE_CHECKING:
    from nexus_channel_wechat.voice_out import VoiceSender

LOGGER = logging.getLogger("nexus.channel.wechat")

#: 仓库根相对通道包的深度：``channels/wechat_desktop/src/nexus_channel_wechat``
_REPO_ROOT = Path(__file__).resolve().parents[4]


def _env_file_conflicts(path: Path) -> list[str]:
    """``.env`` 里写了、但进程环境里已有且取值不同的键。

    ``load_dotenv(override=False)`` 的设计意图是"命令行可临时覆盖"，
    但一个残留的 shell 变量会让 ``.env`` **静默**失效。2026-11-10 实测：
    终端里留着 ``NEXUS_CHANNEL_STICKER_DRY_RUN=true``（而 ``.env`` 写的是
    ``false``），通道因此一直在 dry-run，现象却是"表情发不出去"——
    日志里只有一行 dry 的 warning，完全看不出是配置被压住了。

    这里只报告冲突、不改变优先级：显式覆盖仍然有效，但必须留下痕迹。
    """
    try:
        from dotenv import dotenv_values

        values = dotenv_values(path)
    except Exception as exc:  # 读不出来不影响启动，只是少了这层提示
        LOGGER.debug("读取 .env 失败（忽略）：%s", exc)
        return []
    conflicts: list[str] = []
    for key, value in values.items():
        current = os.environ.get(key)
        if current is not None and value is not None and current.strip() != value.strip():
            conflicts.append(key)
    return conflicts


def _load_env_file() -> Path | None:
    """加载 ``.env``，让两个进程看到同一份配置。

    平台侧用 pydantic-settings 自动读仓库根 ``.env``，而本通道是独立进程、
    默认只读 ``os.environ``。此前的结果是"在 ``.env`` 里配了白名单，
    通道却没生效、也不报错"——排查很久才发现两边配置源不同。

    ``override=False``：真实环境变量优先，方便命令行临时覆盖。
    依次尝试 显式指定 → 当前目录 → 仓库根。
    """
    candidates = []
    explicit = os.environ.get("NEXUS_CHANNEL_ENV_FILE", "")
    if explicit:
        candidates.append(Path(explicit))
    candidates.extend([Path.cwd() / ".env", _REPO_ROOT / ".env"])

    for path in candidates:
        if path.is_file():
            conflicts = _env_file_conflicts(path)
            load_dotenv(path, override=False)
            if conflicts:
                LOGGER.warning(
                    "环境变量压过了 .env 里的同名配置：%s（shell 里残留的 set 会让 .env 失效）",
                    ", ".join(sorted(conflicts)),
                )
            return path
    return None


def _build_source(config: ChannelConfig) -> MessageSource:
    kind = os.environ.get("NEXUS_CHANNEL_SOURCE", "wechat")
    if kind == "fixture":
        path = os.environ.get("NEXUS_CHANNEL_FIXTURE_PATH", "")
        if not path:
            raise SystemExit("fixture 模式需要 NEXUS_CHANNEL_FIXTURE_PATH")
        return FixtureSource(Path(path))

    image_reader = None
    sticker_reader = None
    video_reader = None
    voice_reader = None
    #: 引用消息里被引用的那张表情/图片。与普通表情共用同一个读取器（收藏桶 → 会话缓存）。
    quoted_reader = None
    quoted_image_reader = None
    if config.voice_asr_enabled:
        try:
            from nexus_channel_wechat.asr import SiliconFlowAsr
            from nexus_channel_wechat.local_voices import (
                LocalVoiceTranscriber,
                download_voice_bytes,
            )
            from nexus_channel_wechat.silk import check_node

            check_node()
            wechatauto = load_wechatauto(config.wechatauto_path)

            def media_factory(db: Any) -> Any:
                return wechatauto.MediaDownloader(db)

            asr = SiliconFlowAsr(
                config.voice_asr_api_key,
                base_url=config.voice_asr_base_url,
                model=config.voice_asr_model,
                timeout_seconds=config.voice_asr_timeout_seconds,
            )
            voice_reader = LocalVoiceTranscriber(
                download=lambda db, raw: download_voice_bytes(db, raw, media_factory=media_factory),
                transcribe=asr.transcribe,
                media_factory=media_factory,
            )
            LOGGER.info("media.readiness voice=true model=%s", config.voice_asr_model)
        except Exception as error:  # Node 缺失等情况不阻塞文本链路
            LOGGER.warning(
                "voice.readiness status=unavailable code=%s; 语音保留 [语音] 占位",
                getattr(error, "code", type(error).__name__),
            )
    if not config.vision_enabled:
        LOGGER.warning("media.readiness status=disabled reason=vision_disabled")
    else:
        try:
            if config.test_chat_id and config.test_chat_id not in config.whitelist:
                raise MediaKeyError("media_test_chat_not_allowlisted")
            if not config.whitelist:
                raise MediaKeyError("media_vision_scope_unconfigured")
            if not config.media_key_file or not config.self_wxid:
                raise MediaKeyError("media_keys_unconfigured")
            if config.media_key_auto_refresh:
                check_decoder()
                scope, verified_samples = initialize_current_client(
                    account=config.self_wxid,
                    instance=config.channel_instance_id,
                    sample=config.media_key_sample_file,
                    output=config.media_key_file,
                )
                LOGGER.info(
                    "media.key_auto_refresh_succeeded verified_samples=%d",
                    verified_samples,
                )
            else:
                version, session = running_client_identity()
                scope = KeyScope(config.self_wxid, config.channel_instance_id, version, session)
            store = MediaKeyStore(Path(config.media_key_file))
            store.load(scope)
            if not config.media_key_auto_refresh:
                check_decoder()
            image_reader = LocalImageReader(store, scope)
            sticker_reader = LocalStickerReader(store, scope)
            quoted_reader = sticker_reader.read_quoted
            quoted_image_reader = image_reader.read_by_server_id
            # 视频封面是明文 jpg，不需要密钥——所以即使密钥失效，封面仍可读。
            video_reader = LocalVideoThumbnailReader()
            LOGGER.info(
                "media.readiness status=ready static_images=true videos=true scope_chats=%s",
                len(config.whitelist),
            )
        except (MediaKeyError, ImageDecodeError, OSError, ImportError, RuntimeError) as error:
            LOGGER.warning(
                "media.readiness status=unavailable code=%s; 普通文字继续处理",
                str(error)
                if isinstance(error, (MediaKeyError, ImageDecodeError))
                else "media_decoder_unavailable",
            )
            if config.media_key_auto_refresh:
                LOGGER.error("media.key_auto_refresh_failed; refusing channel startup")
                raise SystemExit(2) from error
    return WechatDbSource.open(
        config.wechatauto_path,
        self_wxid=config.self_wxid,
        whitelist=config.whitelist,
        policy_refresher=(
            PolicyRefresher(
                platform_url=config.platform_url,
                tenant_id=config.tenant_id,
                channel_instance_id=config.channel_instance_id,
                token=config.internal_api_token,
                fallback_whitelist=config.whitelist,
                creator_chat_id=config.owner_channel_user_id,
                refresh_seconds=config.access_policy_refresh_seconds,
                max_stale_seconds=config.access_policy_max_stale_seconds,
            )
            if config.internal_api_token
            else None
        ),
        startup_backlog_seconds=config.startup_backlog_seconds,
        image_reader=image_reader,
        sticker_reader=sticker_reader,
        video_reader=video_reader,
        voice_reader=voice_reader,
        quoted_reader=quoted_reader,
        quoted_image_reader=quoted_image_reader,
        test_chat_id=config.test_chat_id,
    )


def _load_sticker_catalog(
    config: ChannelConfig, sender: Any, source: MessageSource
) -> StickerCatalogRefresher | None:
    """把收藏表情目录交给发送后端，并返回一个增量刷新器。

    没有目录、没有密钥、没开开关时都**静默跳过**——发表情是增强项，
    任何一步不满足都只影响"这次不发表情"，不能影响文字链路。
    """
    if not config.sticker_send_enabled:
        return None
    if not isinstance(sender, UiaSender):
        return None
    if not isinstance(source, WechatDbSource):
        LOGGER.warning("表情发送需要本机消息源，当前来源不支持，已跳过")
        return None
    try:
        labels = load_labels(config.sticker_catalog_file)
        stickers = build_catalog(source._db, source.read_favorite_sticker, labels)
    except Exception as exc:  # 目录构建失败不该拦住通道启动
        LOGGER.warning("表情目录构建失败：%s", type(exc).__name__)
        return None
    if stickers:
        sender.use_stickers(stickers)
    else:
        LOGGER.warning("表情目录为空（收藏表情未读到素材），本次不发表情")
    _autolabel_new_stickers(config, source, labels)
    return StickerCatalogRefresher(
        catalog_file=config.sticker_catalog_file,
        favorites=lambda: favorite_md5s(source._db),
        read_frames=source.read_favorite_sticker,
        publish=sender.use_stickers,
        autolabel=config.sticker_autolabel,
        known=[entry.md5 for entry in stickers],
    )


def _has_label(value: Any) -> bool:
    """文件里这一条算不算"已经有**可用**标签"。

    **V1 的字符串标签不算**：4 个字的情绪词撑不起检索（没有 ``substitutes``
    就没有可嵌入的句子，也没有 ``scene`` 能做去冗余）。2026-11-25 首次上线时
    最常用的那 7 张全是 V1，于是它们进不了 ``agent_stickers``、检索永远看不到
    ——"装了 V2 却没生效"的典型形状。所以这里把 V1 判成"需要重打"。
    """
    return not needs_label(value)


def _autolabel_new_stickers(
    config: ChannelConfig, source: WechatDbSource, labels: dict[str, Any]
) -> None:
    """给"收藏里有、标签文件里没有"的表情补标（后台，不挡启动）。

    旧路径要求人工跑 ``scripts/describe_stickers.py`` 再重启，实际结果是
    **加了收藏就再也没人跑**：新表情永远没有标签，等于加了个寂寞。
    这条路径让它自己长——补完写回文件，平台侧按 mtime 热加载即可生效。
    运行中新增的收藏由 ``StickerCatalogRefresher`` 接着补，两处共用同一份实现。
    """
    if not config.sticker_autolabel:
        return
    try:
        favourites = favorite_md5s(source._db)
    except Exception as exc:
        LOGGER.info("sticker.autolabel_skipped error=%s", type(exc).__name__)
        return
    # 空标签也算"没有"：旧文件里可能留着 label 为空的占位。
    missing = [md5 for md5 in sorted(favourites) if not _has_label(labels.get(md5))]
    label_missing(
        catalog_file=config.sticker_catalog_file,
        missing=missing,
        read_frames=source.read_favorite_sticker,
    )


def _build_sink(config: ChannelConfig) -> EventSink:
    if os.environ.get("NEXUS_CHANNEL_SINK", "http") == "stdout":
        return StdoutSink()
    return HttpSink(config.platform_url, internal_api_token=config.internal_api_token)


def _build_consumer(
    config: ChannelConfig,
    sender: OutboundSender,
    voice_pilot: VoicePilot | None = None,
) -> ResponseConsumer:
    client = Redis.from_url(
        config.redis_url, decode_responses=True, socket_connect_timeout=3, socket_timeout=5
    )

    return ResponseConsumer(
        client,
        sender,
        stream=config.event_stream,
        group=config.consumer_group,
        consumer_name=f"{config.channel_instance_id}-{os.getpid()}",
        channel_instance_id=config.channel_instance_id,
        tenant_id=config.tenant_id,
        sticker_daily_limit=config.sticker_daily_limit,
        breaker=CircuitBreaker(
            failure_threshold=config.breaker_failures,
            cooldown_seconds=config.breaker_cooldown_seconds,
        ),
        source_preflight=(
            HttpResponseSourcePreflight(
                config.platform_url,
                token=config.internal_api_token,
            )
            if config.internal_api_token
            else None
        ),
        voice_pilot_sender=voice_pilot.send_response if voice_pilot is not None else None,
    )


def _build_voice_sender(
    config: ChannelConfig, sender: OutboundSender, resources: ExitStack
) -> VoiceSender | None:
    """装配语音发送器。任何一步不满足都**只关闭语音**，不影响文字链路。"""
    if not config.voice_send_enabled:
        return None
    if not isinstance(sender, UiaSender):
        LOGGER.warning(
            "语音发送需要 uia 发送后端（当前 backend=%s），本次关闭语音", config.send_backend
        )
        return None
    from nexus_channel_wechat.voice_out import VoiceSender

    try:
        with ExitStack() as setup:
            tts = build_tts(config, warmup_local=False)
            setup.callback(tts.close)
            if isinstance(tts, QwenCloneTts):
                tts.prewarm()
            voice = VoiceSender(config, sender, tts=tts)
            status = voice.status()
            resources.enter_context(setup.pop_all())
    except Exception as exc:
        code = exc.code if isinstance(exc, TtsError) else type(exc).__name__
        LOGGER.warning("语音合成初始化失败：%s %s", voice_description(config), code)
        return None
    LOGGER.info(
        "语音发送：enabled=true dry_run=%s %s outputs=%s inputs=%s",
        status.dry_run,
        voice_description(config),
        " | ".join(status.output_devices) or "（无）",
        " | ".join(status.input_devices) or "（无）",
    )
    return voice


def main() -> int:
    with ExitStack() as resources:
        return _run(resources)


def _run(resources: ExitStack) -> int:
    env_path = _load_env_file()
    logging.basicConfig(
        level=os.environ.get("NEXUS_CHANNEL_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
    )
    LOGGER.info("配置文件：%s", env_path or "（未找到 .env，只用进程环境变量）")

    config = ChannelConfig.from_env()
    if sys.platform != "win32" and (
        config.send_backend != "dry" or os.environ.get("NEXUS_CHANNEL_SOURCE") != "fixture"
    ):
        LOGGER.error("Linux 当前只支持 fixture 采集与 dry 发送")
        return 2
    # **必须把表情开关的生效值打出来**。``_load_env_file`` 用的是
    # ``override=False``（真实环境变量优先，方便命令行临时覆盖），于是一个
    # 残留的 shell 变量会让 ``.env`` 里的值被静默忽略——2026-11-10 实测：
    # 终端里留着 ``NEXUS_CHANNEL_STICKER_DRY_RUN=true``，而 ``.env`` 写的是
    # ``false``，通道一直 dry-run，用户看到的却是"表情发不出去"，
    # 日志里只有一行 dry 的 warning，看不出是配置被压住了。
    LOGGER.info(
        "表情开关：send_enabled=%s dry_run=%s（环境变量优先于 .env）",
        config.sticker_send_enabled,
        config.sticker_dry_run,
    )
    # 语音同理：一个残留的 shell 变量会让"我明明关了"变成"它怎么在发/怎么不发"。
    LOGGER.info(
        "语音开关：send_enabled=%s dry_run=%s（环境变量优先于 .env）",
        config.voice_send_enabled,
        config.voice_send_dry_run,
    )
    if config.send_backend == "uia" or os.environ.get("NEXUS_CHANNEL_PREFLIGHT", "") in {
        "1",
        "true",
        "yes",
    }:
        # DR-006 第 4 条：发送前必须证明版本/密钥/锚点可用，失败即拒启。
        # dry 模式下只打印报告不阻断（入站仍可读）；uia 模式下阻断即退出。
        report = run_preflight(config.wechatauto_path)
        (LOGGER.info if report.ok else LOGGER.error)("启动自检：\n%s", report.render())
        if not report.ok and config.send_backend == "uia":
            LOGGER.error("自检未通过，拒绝启用 uia 发送")
            return 2

    sender = build_sender(config)
    source = _build_source(config)
    sink = _build_sink(config)
    sticker_refresher = _load_sticker_catalog(config, sender, source)
    voice_sender = _build_voice_sender(config, sender, resources)
    voice_pilot = None
    if voice_sender is not None:
        try:
            window = PilotWindow.from_env(os.environ)
            if window is None:
                raise ValueError("voice output requires continuous mode or a bounded pilot window")
            voice_pilot = VoicePilot(config, window, voice_sender)
            LOGGER.info("语音运行模式：%s", "全天" if window.start is None else "定时试运行")
        except ValueError as exc:
            LOGGER.error("语音出站未启用：%s", exc)
    LOGGER.info(
        "配置：instance=%s backend=%s platform=%s",
        config.channel_instance_id,
        config.send_backend,
        config.platform_url,
    )

    allowed_chats = getattr(source, "allowed_chats", None)
    close_source = getattr(source, "close", None)
    mapper = ImageEventMapper(
        config=config,
        read=getattr(source, "read_local_image", None),
        read_sticker=getattr(source, "read_local_sticker", None),
        read_video=getattr(source, "read_local_video", None),
        read_voice=getattr(source, "read_local_voice", None),
        read_quoted=getattr(source, "read_quoted_media", None),
        read_quoted_voice=getattr(source, "read_quoted_voice", None),
        upload=sink.upload_image if isinstance(sink, HttpSink) else None,
        defer_missing_local=True,
        # 图片/语音的准入**必须与采集用同一份策略**：采集走平台下发的实时
        # ACL，图片却按启动时的 env 判，于是"刚加进白名单的群"仍然被判未获准
        # （2026-11-24 实测 13:25 加入、13:26–14:55 仍 11 次拒绝）。
        whitelist=(lambda: tuple(allowed_chats())) if callable(allowed_chats) else None,
    )
    agent = ChannelAgent(
        source=source,
        mapper=mapper,
        sink=sink,
        poll_interval_seconds=config.poll_interval_seconds,
    )

    consumer = _build_consumer(config, sender, voice_pilot)
    contact_lookup_server: ContactLookupServer | None = None
    if config.owner_channel_user_id and config.internal_api_token:
        resolve_contacts = getattr(source, "resolve_contacts_exact", None)
        if not callable(resolve_contacts):
            LOGGER.error("已配置访问控制，但当前消息源不支持本机联系人精确查找")
            if callable(close_source):
                close_source()
            return 2
        contact_lookup_server = ContactLookupServer(
            resolve_contacts,
            token=config.internal_api_token,
            tenant_id=config.tenant_id,
            channel_instance_id=config.channel_instance_id,
        )
        try:
            contact_lookup_server.start()
        except OSError:
            if callable(close_source):
                close_source()
            LOGGER.exception("本机联系人查找服务无法启动")
            return 2

    run_once = os.environ.get("NEXUS_CHANNEL_ONCE", "") in {"1", "true", "yes"}
    outbound_stop = threading.Event()
    outbound: threading.Thread | None = None
    if not run_once:
        outbound = threading.Thread(
            target=consumer.run_forever,
            args=(outbound_stop,),
            name="outbound-consumer",
            daemon=True,
        )
        outbound.start()
    # 收藏夹增量刷新：她刚收藏的表情要能**立刻发**，不能等下次重启。
    # 只读库、不驱动界面，所以放进后台线程；``stop`` 与出站消费共用，
    # 退出时一起收。
    if sticker_refresher is not None:
        threading.Thread(
            target=sticker_refresher.run_forever,
            args=(outbound_stop,),
            name="sticker-catalog-refresh",
            daemon=True,
        ).start()

    try:
        if run_once:
            accepted = agent.run_once()
            LOGGER.info("单轮完成：入站接受 %d 条", accepted)
            try:
                consumer.ensure_group()
                LOGGER.info("单轮完成：出站 %s", consumer.run_once())
            except redis.RedisError as exc:
                LOGGER.warning("本轮出站 Redis 不可用：%s", type(exc).__name__)
            return 0
        agent.run_forever()
    finally:
        outbound_stop.set()
        if outbound is not None:
            outbound.join(timeout=5)
        if contact_lookup_server is not None:
            contact_lookup_server.close()
        if callable(close_source):
            close_source()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
