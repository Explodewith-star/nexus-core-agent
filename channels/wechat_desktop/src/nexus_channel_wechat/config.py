"""通道配置。全部来自环境变量，前缀 ``NEXUS_CHANNEL_``。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DOUBAO_DEFAULT_SPEAKER = "zh_female_mengyatou_uranus_bigtts"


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
    #: 发表情（点表情面板）。**默认关闭**：面板不在 UIA 树里，只能按坐标点，
    #: 点错一格就是把别的表情发出去且撤不回来。
    sticker_send_enabled: bool = False
    sticker_daily_limit: int = 4
    #: 表情 dry-run：面板照开、匹配照样算，但**不点**。默认 True，
    #: 让人先在日志里看到"本会点哪一格、置信度多少"，确认后再关掉。
    sticker_dry_run: bool = True
    #: 收藏表情的语义标签缓存（md5 -> 结构化标签）。没有它模型不知道该发哪个。
    sticker_catalog_file: str = ""
    #: 允许她**自己收藏**别人发的表情（右键 → 添加到表情）。
    #: 默认关：收藏是永久性账号改动（收藏夹只增不减），而这条路径要驱动界面点击。
    #: 打开前必须先跑 scripts/probe_sticker_favorite.py 单条验证回读。
    sticker_favorite_enabled: bool = False
    #: 启动时给"新收藏、还没标签"的表情自动补标（写回同一个文件）。
    #: 关掉就回到"人工跑 scripts/describe_stickers.py + 重启"的老路。
    sticker_autolabel: bool = True

    self_wxid: str = ""
    whitelist: tuple[str, ...] = field(default_factory=tuple)
    owner_channel_user_id: str = ""
    test_chat_id: str = ""
    internal_api_token: str = ""
    access_policy_refresh_seconds: float = 30.0
    access_policy_max_stale_seconds: float = 300.0
    wechatauto_path: str = ""
    vision_enabled: bool = False
    media_key_file: str = ""
    media_key_auto_refresh: bool = False
    media_key_sample_file: str = ""
    #: 语音转写。**默认关闭**：它会把音频发到第三方 ASR（硅基流动），
    #: 属于"要不要把声音内容交给外部"的决定，必须显式开启。
    voice_asr_enabled: bool = False
    voice_asr_api_key: str = ""
    voice_asr_base_url: str = "https://api.siliconflow.cn/v1"
    voice_asr_model: str = "FunAudioLLM/SenseVoiceSmall"
    voice_asr_timeout_seconds: float = 45.0

    #: 在 Windows 微信录音面板中使用虚拟麦克风发一条原生语音。
    voice_send_enabled: bool = False
    #: 语音 dry-run：合成、回环、定位按钮全都照做，但**不按按钮**。
    voice_send_dry_run: bool = True
    #: 虚拟声卡端点名的别名表（逗号分隔，按顺序优先）。MME 把设备名截断到
    #: 31 个字符，装机后可能叫 ``CABLE Input (VB-Audio Virtual``。
    voice_output_device_hint: str = "CABLE Input,CABLE In"
    voice_input_device_hint: str = "CABLE Output,CABLE Out"
    #: 一条语音的时长闸门。太短是"咳一声"，太长是播报（真人说话 2~15 秒）。
    voice_min_seconds: float = 0.8
    voice_max_seconds: float = 20.0
    #: 观察到微信开始采集后、首个音节前的留白。
    voice_lead_seconds: float = 0.45
    #: 放完再留一点尾巴，避免最后一个字被截。
    voice_tail_seconds: float = 0.35
    #: 回环判"听到了"的 RMS 阈值（约 -40 dBFS）：高于安静房间底噪、
    #: 远低于正常说话。低于它说明默认麦克风不是 CABLE Output。
    voice_loopback_threshold: float = 0.01
    #: 点击发送后等本地库出现匹配本人语音的时限（秒）。
    voice_verify_timeout: float = 12.0
    #: 语音合成（硅基流动 CosyVoice2）。没 Key 时整块降级：语音发送自动关闭。
    voice_tts_provider: str = ""
    voice_qwen_model_size: str = "1.7b"
    voice_doubao_api_key: str = field(default="", repr=False)
    voice_doubao_speaker: str = DOUBAO_DEFAULT_SPEAKER
    voice_tts_api_key: str = field(default="", repr=False)
    voice_tts_base_url: str = "https://api.siliconflow.cn/v1"
    voice_tts_model: str = "FunAudioLLM/CosyVoice2-0.5B"
    voice_tts_voice: str = "FunAudioLLM/CosyVoice2-0.5B:anna"
    voice_tts_reference_wav: Path | None = None
    voice_tts_timeout_seconds: float = 60.0
    voice_vivian_port: int = 0
    voice_switch_communications: bool = False
    voice_owner_unlimited: bool = False

    #: 模拟打字速度（字/秒）。vendor 用「剪贴板 + Ctrl+V」一次性粘贴，
    #: 从客户端看是"输入框突然出现一整段文字"，与真人逐字输入差异极大。
    #: 无法改成逐字输入（输入法状态不可控、易出错），只能在粘贴前等待，
    #: 让整体时间分布接近真人。0 表示不等待（仅调试用，有风控风险）。
    typing_speed_cps: float = 4.0
    #: 单条消息的模拟打字等待上限（秒），防止超长文本等到天荒地老。
    typing_max_seconds: float = 90.0
    #: 连续失败多少次打开熔断（W2-7）。
    breaker_failures: int = 3
    #: 熔断冷却时长（秒）。
    breaker_cooldown_seconds: float = 1800.0

    def __post_init__(self) -> None:
        if self.sticker_daily_limit < 0:
            raise ValueError("NEXUS_STICKER_SAME_GLOBAL_PER_DAY 不能为负")
        if self.send_backend not in {"dry", "uia"}:
            raise ValueError(f"未知的 send_backend: {self.send_backend}")
        if self.poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds 必须为正")
        if self.typing_speed_cps < 0:
            raise ValueError("typing_speed_cps 不能为负")
        if self.typing_max_seconds < 0:
            raise ValueError("typing_max_seconds 不能为负")
        if self.access_policy_refresh_seconds <= 0:
            raise ValueError("access_policy_refresh_seconds 必须为正")
        if self.access_policy_max_stale_seconds < self.access_policy_refresh_seconds:
            raise ValueError("access_policy_max_stale_seconds 不能小于刷新间隔")
        if self.internal_api_token and len(self.internal_api_token) < 32:
            raise ValueError("NEXUS_INTERNAL_API_TOKEN 至少需要 32 个字符")
        if self.owner_channel_user_id and not self.internal_api_token:
            raise ValueError(
                "设置 NEXUS_OWNER_CHANNEL_USER_ID 时必须同时设置 NEXUS_INTERNAL_API_TOKEN"
            )
        if self.vision_enabled and not self.internal_api_token:
            raise ValueError("图片理解必须配置 NEXUS_INTERNAL_API_TOKEN")
        if self.media_key_auto_refresh:
            if not self.vision_enabled:
                raise ValueError("自动刷新媒体密钥要求启用图片理解")
            if not self.media_key_file or not self.media_key_sample_file:
                raise ValueError("自动刷新媒体密钥必须配置密钥文件和固定V2样本")
            if not Path(self.media_key_sample_file).is_absolute():
                raise ValueError("NEXUS_CHANNEL_MEDIA_KEY_SAMPLE_FILE 必须是绝对路径")
        if self.voice_asr_enabled and not self.voice_asr_api_key:
            raise ValueError("语音转写需要 NEXUS_VOICE_ASR_API_KEY（或 NEXUS_SILICONFLOW_API_KEY）")
        if not 0 <= self.voice_vivian_port <= 65535:
            raise ValueError("语音服务端口无效")
        if self.voice_send_enabled and not (
            self.voice_tts_provider or self.voice_tts_api_key or self.voice_vivian_port
        ):
            raise ValueError("语音发送需要 NEXUS_VOICE_TTS_API_KEY（或 NEXUS_SILICONFLOW_API_KEY）")
        if self.voice_min_seconds < 0 or self.voice_max_seconds <= self.voice_min_seconds:
            raise ValueError("语音时长闸门非法：必须 0 <= min < max")
        if not 0.0 <= self.voice_loopback_threshold <= 1.0:
            raise ValueError("NEXUS_CHANNEL_VOICE_LOOPBACK_THRESHOLD 必须在 [0, 1]")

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
        tenant = get_or("TENANT_ID", "t1")
        instance = get_or("INSTANCE_ID", "wx-1")
        reference_wav = get("VOICE_TTS_REFERENCE_WAV").strip()
        return cls(
            platform_url=get_or("PLATFORM_URL", "http://127.0.0.1:8000"),
            tenant_id=tenant,
            workspace_id=workspace or None,
            channel_instance_id=instance,
            adapter_version=get_or("ADAPTER_VERSION", "0.1.0"),
            send_backend=get_or("SEND_BACKEND", "dry"),
            poll_interval_seconds=float(get_or("POLL_INTERVAL_SECONDS", "2.0")),
            startup_backlog_seconds=int(get_or("STARTUP_BACKLOG_SECONDS", "120")),
            timezone=get_or("TIMEZONE", "Asia/Shanghai"),
            redis_url=get_or(
                "REDIS_URL", source.get("NEXUS_REDIS_URL") or "redis://127.0.0.1:6380/0"
            ),
            event_stream=get_or("EVENT_STREAM", "nexus.events"),
            consumer_group=get_or("CONSUMER_GROUP", "wechat"),
            rhythm=rhythm,
            send_verify=get("SEND_VERIFY", "true").lower() in {"1", "true", "yes"},
            verify_target_chat=get("VERIFY_TARGET_CHAT", "true").lower() in {"1", "true", "yes"},
            skip_when_fullscreen=get("SKIP_WHEN_FULLSCREEN", "true").lower()
            in {"1", "true", "yes"},
            restore_foreground=get("RESTORE_FOREGROUND", "true").lower() in {"1", "true", "yes"},
            sticker_send_enabled=get("STICKER_SEND_ENABLED", "false").lower()
            in {"1", "true", "yes"},
            sticker_daily_limit=int(source.get("NEXUS_STICKER_SAME_GLOBAL_PER_DAY") or "4"),
            sticker_dry_run=get("STICKER_DRY_RUN", "true").lower() in {"1", "true", "yes"},
            sticker_catalog_file=get("STICKER_CATALOG_FILE").strip(),
            sticker_autolabel=get("STICKER_AUTOLABEL", "true").lower() in {"1", "true", "yes"},
            self_wxid=get("SELF_WXID"),
            whitelist=whitelist,
            owner_channel_user_id=source.get("NEXUS_OWNER_CHANNEL_USER_ID", "").strip(),
            test_chat_id=get("TEST_CHAT_ID"),
            internal_api_token=source.get("NEXUS_INTERNAL_API_TOKEN", "").strip(),
            access_policy_refresh_seconds=float(get_or("ACCESS_POLICY_REFRESH_SECONDS", "30")),
            access_policy_max_stale_seconds=float(get_or("ACCESS_POLICY_MAX_STALE_SECONDS", "300")),
            wechatauto_path=get("WECHATAUTO_PATH"),
            vision_enabled=source.get("NEXUS_VISION_ENABLED", "false").lower()
            in {"1", "true", "yes"},
            media_key_file=get("MEDIA_KEY_FILE"),
            media_key_auto_refresh=get("MEDIA_KEY_AUTO_REFRESH", "false").lower()
            in {"1", "true", "yes"},
            media_key_sample_file=get("MEDIA_KEY_SAMPLE_FILE").strip(),
            voice_asr_enabled=source.get("NEXUS_VOICE_ASR_ENABLED", "false").lower()
            in {"1", "true", "yes"},
            voice_asr_api_key=(
                source.get("NEXUS_VOICE_ASR_API_KEY", "").strip()
                or source.get("NEXUS_SILICONFLOW_API_KEY", "").strip()
            ),
            voice_asr_base_url=get_or("VOICE_ASR_BASE_URL", "https://api.siliconflow.cn/v1"),
            voice_asr_model=get_or("VOICE_ASR_MODEL", "FunAudioLLM/SenseVoiceSmall"),
            voice_asr_timeout_seconds=float(get_or("VOICE_ASR_TIMEOUT_SECONDS", "45")),
            voice_send_enabled=get("VOICE_SEND_ENABLED", "false").lower() in {"1", "true", "yes"},
            voice_send_dry_run=get("VOICE_SEND_DRY_RUN", "true").lower() in {"1", "true", "yes"},
            voice_output_device_hint=get_or("VOICE_OUTPUT_DEVICE_HINT", "CABLE Input,CABLE In"),
            voice_input_device_hint=get_or("VOICE_INPUT_DEVICE_HINT", "CABLE Output,CABLE Out"),
            voice_min_seconds=float(get_or("VOICE_MIN_SECONDS", "0.8")),
            voice_max_seconds=float(get_or("VOICE_MAX_SECONDS", "20")),
            voice_lead_seconds=float(get_or("VOICE_LEAD_SECONDS", "0.45")),
            voice_tail_seconds=float(get_or("VOICE_TAIL_SECONDS", "0.35")),
            voice_loopback_threshold=float(get_or("VOICE_LOOPBACK_THRESHOLD", "0.01")),
            voice_verify_timeout=float(get_or("VOICE_VERIFY_TIMEOUT", "12")),
            voice_tts_provider=get("VOICE_TTS_PROVIDER").strip().lower(),
            voice_qwen_model_size=get_or("VOICE_QWEN_MODEL_SIZE", "1.7b").strip().lower(),
            voice_doubao_api_key=get("VOICE_DOUBAO_API_KEY").strip(),
            voice_doubao_speaker=get("VOICE_DOUBAO_SPEAKER").strip() or DOUBAO_DEFAULT_SPEAKER,
            voice_tts_api_key=(
                source.get("NEXUS_VOICE_TTS_API_KEY", "").strip()
                or source.get("NEXUS_SILICONFLOW_API_KEY", "").strip()
            ),
            voice_tts_base_url=get_or("VOICE_TTS_BASE_URL", "https://api.siliconflow.cn/v1"),
            voice_tts_model=get_or("VOICE_TTS_MODEL", "FunAudioLLM/CosyVoice2-0.5B"),
            voice_tts_voice=get_or("VOICE_TTS_VOICE", "FunAudioLLM/CosyVoice2-0.5B:anna"),
            voice_tts_reference_wav=Path(reference_wav) if reference_wav else None,
            voice_tts_timeout_seconds=float(get_or("VOICE_TTS_TIMEOUT_SECONDS", "60")),
            voice_vivian_port=int(get_or("VOICE_VIVIAN_PORT", "0")),
            voice_switch_communications=get("VOICE_SWITCH_COMMUNICATIONS").lower()
            in {"1", "true", "yes"},
            voice_owner_unlimited=get("VOICE_OWNER_UNLIMITED").lower() in {"1", "true", "yes"},
            typing_speed_cps=float(get_or("TYPING_SPEED_CPS", "4.0")),
            typing_max_seconds=float(get_or("TYPING_MAX_SECONDS", "90")),
            breaker_failures=int(get_or("BREAKER_FAILURES", "3")),
            breaker_cooldown_seconds=float(get_or("BREAKER_COOLDOWN_SECONDS", "1800")),
        )
