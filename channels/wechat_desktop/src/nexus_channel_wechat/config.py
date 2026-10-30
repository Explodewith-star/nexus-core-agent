"""通道配置。全部来自环境变量，前缀 ``NEXUS_CHANNEL_``。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass(frozen=True, kw_only=True)
class ChannelConfig:
    """适配器配置。"""

    platform_url: str = "http://127.0.0.1:8000"
    tenant_id: str = "t1"
    workspace_id: str | None = "w1"
    channel_instance_id: str = "wx-1"
    adapter_version: str = "0.1.0"

    send_backend: str = "dry"
    poll_interval_seconds: float = 2.0
    startup_backlog_seconds: int = 120
    timezone: str = "Asia/Shanghai"

    redis_url: str = "redis://127.0.0.1:6379/0"
    event_stream: str = "nexus.events"
    consumer_group: str = "wechat"

    #: wechatauto 的拟人节奏档位：natural / calm / fast / off。
    #: 默认 calm——vendor 默认的 natural 对"面向真人会话"仍偏快。
    #: 触发过风控的教训见 vendor/wechatauto/rhythm.py 文档字符串。
    rhythm: str = "calm"
    #: 发送后是否用数据库回读确认（DR-006 第 6 条）。
    send_verify: bool = True
    #: 发送前是否硬校验目标会话（防止发到别人那儿）。
    verify_target_chat: bool = True
    #: 前台是全屏应用/黑名单进程时跳过发送，不抢焦点。
    skip_when_fullscreen: bool = True

    self_wxid: str = ""
    whitelist: tuple[str, ...] = field(default_factory=tuple)
    wechatauto_path: str = ""

    def __post_init__(self) -> None:
        if self.send_backend not in {"dry", "uia"}:
            raise ValueError(f"未知的 send_backend: {self.send_backend}")
        if self.poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds 必须为正")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> ChannelConfig:
        source = os.environ if env is None else env

        def get(name: str, default: str = "") -> str:
            return source.get(f"NEXUS_CHANNEL_{name}", default)

        workspace = get("WORKSPACE_ID", "w1")
        whitelist = tuple(item.strip() for item in get("WHITELIST").split(",") if item.strip())
        rhythm = get("RHYTHM", "calm")
        if rhythm not in {"natural", "calm", "fast", "off"}:
            raise ValueError(f"未知的 rhythm 档位：{rhythm}")
        return cls(
            platform_url=get("PLATFORM_URL", "http://127.0.0.1:8000"),
            tenant_id=get("TENANT_ID", "t1"),
            workspace_id=workspace or None,
            channel_instance_id=get("INSTANCE_ID", "wx-1"),
            adapter_version=get("ADAPTER_VERSION", "0.1.0"),
            send_backend=get("SEND_BACKEND", "dry"),
            poll_interval_seconds=float(get("POLL_INTERVAL_SECONDS", "2.0")),
            startup_backlog_seconds=int(get("STARTUP_BACKLOG_SECONDS", "120")),
            timezone=get("TIMEZONE", "Asia/Shanghai"),
            redis_url=get("REDIS_URL", "redis://127.0.0.1:6380/0"),
            event_stream=get("EVENT_STREAM", "nexus.events"),
            consumer_group=get("CONSUMER_GROUP", "wechat"),
            rhythm=rhythm,
            send_verify=get("SEND_VERIFY", "true").lower() in {"1", "true", "yes"},
            verify_target_chat=get("VERIFY_TARGET_CHAT", "true").lower() in {"1", "true", "yes"},
            skip_when_fullscreen=get("SKIP_WHEN_FULLSCREEN", "true").lower()
            in {"1", "true", "yes"},
            self_wxid=get("SELF_WXID"),
            whitelist=whitelist,
            wechatauto_path=get("WECHATAUTO_PATH"),
        )
