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
    #: 发送结束后取消微信置顶并还原被 minimize 的遮挡窗口。
    #: vendor 的 ``ensure_visible()`` 会把挡住微信的窗口最小化以便截图/OCR，
    #: 但**从不自动还原**——不调 ``release_foreground()`` 的话，用户每收到
    #: 一条自动回复，VS Code / 浏览器就被永久吞进任务栏。
    restore_foreground: bool = True

    self_wxid: str = ""
    whitelist: tuple[str, ...] = field(default_factory=tuple)
    wechatauto_path: str = ""

    #: 模拟打字速度（字/秒）。vendor 用「剪贴板 + Ctrl+V」一次性粘贴，
    #: 从客户端看是"输入框突然出现一整段文字"，与真人逐字输入差异极大。
    #: 无法改成逐字输入（输入法状态不可控、易出错），只能在粘贴前等待，
    #: 让整体时间分布接近真人。0 表示不等待（仅调试用，有风控风险）。
    typing_speed_cps: float = 4.0
    #: 单条消息的模拟打字等待上限（秒），防止超长文本等到天荒地老。
    typing_max_seconds: float = 90.0
    #: ????????????W2-7??
    breaker_failures: int = 3
    #: ??????????
    breaker_cooldown_seconds: float = 1800.0

    def __post_init__(self) -> None:
        if self.send_backend not in {"dry", "uia"}:
            raise ValueError(f"未知的 send_backend: {self.send_backend}")
        if self.poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds 必须为正")
        if self.typing_speed_cps < 0:
            raise ValueError("typing_speed_cps 不能为负")
        if self.typing_max_seconds < 0:
            raise ValueError("typing_max_seconds 不能为负")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> ChannelConfig:
        source = os.environ if env is None else env

        def get(name: str, default: str = "") -> str:
            return source.get(f"NEXUS_CHANNEL_{name}", default)

        def get_or(name: str, default: str) -> str:
            """空字符串视同未设置。

            ``.env`` 模板里留一个空的 ``NEXUS_CHANNEL_REDIS_URL=`` 很常见，
            而 ``source.get()`` 拿到的是 ``""`` 而不是缺省值——于是 url 变成
            空串，出站消费静默连不上。对 URL / ID 这类字段，显式留空没有语义。
            """
            return source.get(f"NEXUS_CHANNEL_{name}") or default

        workspace = get("WORKSPACE_ID", "w1")
        whitelist = tuple(item.strip() for item in get("WHITELIST").split(",") if item.strip())
        rhythm = get("RHYTHM", "calm")
        if rhythm not in {"natural", "calm", "fast", "off"}:
            raise ValueError(f"未知的 rhythm 档位：{rhythm}")
        return cls(
            platform_url=get_or("PLATFORM_URL", "http://127.0.0.1:8000"),
            tenant_id=get_or("TENANT_ID", "t1"),
            workspace_id=workspace or None,
            channel_instance_id=get_or("INSTANCE_ID", "wx-1"),
            adapter_version=get_or("ADAPTER_VERSION", "0.1.0"),
            send_backend=get_or("SEND_BACKEND", "dry"),
            poll_interval_seconds=float(get_or("POLL_INTERVAL_SECONDS", "2.0")),
            startup_backlog_seconds=int(get_or("STARTUP_BACKLOG_SECONDS", "120")),
            timezone=get_or("TIMEZONE", "Asia/Shanghai"),
            redis_url=get_or("REDIS_URL", "redis://127.0.0.1:6380/0"),
            event_stream=get_or("EVENT_STREAM", "nexus.events"),
            consumer_group=get_or("CONSUMER_GROUP", "wechat"),
            rhythm=rhythm,
            send_verify=get("SEND_VERIFY", "true").lower() in {"1", "true", "yes"},
            verify_target_chat=get("VERIFY_TARGET_CHAT", "true").lower() in {"1", "true", "yes"},
            skip_when_fullscreen=get("SKIP_WHEN_FULLSCREEN", "true").lower()
            in {"1", "true", "yes"},
            restore_foreground=get("RESTORE_FOREGROUND", "true").lower() in {"1", "true", "yes"},
            self_wxid=get("SELF_WXID"),
            whitelist=whitelist,
            wechatauto_path=get("WECHATAUTO_PATH"),
            typing_speed_cps=float(get_or("TYPING_SPEED_CPS", "4.0")),
            typing_max_seconds=float(get_or("TYPING_MAX_SECONDS", "90")),
            breaker_failures=int(get_or("BREAKER_FAILURES", "3")),
            breaker_cooldown_seconds=float(get_or("BREAKER_COOLDOWN_SECONDS", "1800")),
        )
