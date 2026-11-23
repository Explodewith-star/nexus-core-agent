"""发送微信**原生语音气泡**（「按住说话」路径）。

为什么绕这么大一圈：微信没有「提交一段新语音」的接口。vendor 的
``ForwardVoiceMessage`` 只能把已有的 SILK 当**文件**转发，发出去是文件不是
语音条。唯一能产生原生气泡的路是——让客户端自己去录一段：

```text
TTS 出 WAV → 播进 CABLE Input（虚拟声卡）
          → CABLE Output 作为系统默认麦克风被微信录到
          → 长按聊天框的「按住说话」→ 松开即发
```

这条路径的每一步都可能是假的，所以每一步都要验：

1. **音频对不对**：``wav.parse_wav`` + 时长闸门（硅基流动给的是流式 WAV，
   头部时长是 21 亿帧，信了就会发出 24 小时的语音）。
2. **微信真能录到吗**：``loopback_check`` 播一小段、同时从**系统默认麦克风**
   录回来量 RMS。静音说明默认麦克风不是 CABLE Output——那时发出去的是一条
   听不见内容的语音，而回采看起来完全成功，是最坏的一种"成功"。
3. **按钮按对了吗**：UIA 定位「按住说话」，定位不到就不发（认不准不发）。
4. **发出去了吗**：按本地库 ``sort_seq`` 水位线回采一条 ``local_type=34``
   的新消息。没回采到 = 结果不确定 → **不可重试**（可能已经在对方手机上了）。

纪律照旧：不 OK 就退回文字（``declined``），绝不发键盘事件，绝不改系统
默认播放设备，绝不自动重试一次已经按下去的长按。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from nexus_channel_wechat.audio_win import (
    AudioDevice,
    AudioDeviceError,
    find_devices,
    list_input_devices,
    list_output_devices,
    loopback_check,
    play_pcm,
)
from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.foreground import is_send_safe
from nexus_channel_wechat.sender import SendResult
from nexus_channel_wechat.tts import TtsError, TtsResult
from nexus_channel_wechat.wav import WavError, check_speakable, parse_wav

LOGGER = logging.getLogger("nexus.channel.wechat.voice")

VOICE_MESSAGE_TYPE = "语音"


class TtsLike(Protocol):
    def synthesize(self, text: str) -> TtsResult: ...


class SenderLike(Protocol):
    """语音发送器需要发送后端的哪几个能力（比 ``UiaSender`` 窄）。"""

    @property
    def gui(self) -> Any: ...

    @property
    def db(self) -> Any: ...

    def uia(self) -> Any: ...

    def resolve_display_name(self, chat_id: str) -> str: ...

    def ensure_target(self, display_name: str) -> tuple[bool, str]: ...

    def restore_foreground(self) -> None: ...


@dataclass(frozen=True, kw_only=True)
class VoiceStatus:
    enabled: bool
    dry_run: bool
    tts: bool
    output_devices: tuple[str, ...]
    input_devices: tuple[str, ...]
    button: tuple[int, int, int, int] | None


class VoiceSender:
    """把一段文字变成一条微信原生语音。一次调用最多按一次长按。"""

    def __init__(
        self,
        config: ChannelConfig,
        sender: SenderLike,
        *,
        tts: TtsLike | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._sender = sender
        self._tts = tts
        self._sleep = sleep
        self.sent = 0
        self.failed = 0

    # ------------------------------------------------------------------ 只读
    def status(self, *, probe_ui: bool = False) -> VoiceStatus:
        button = None
        if probe_ui and self._sender.gui is not None:
            uia = self._sender.uia()
            if uia is not None:
                try:
                    button = uia.voice_button_rect()
                except Exception:
                    button = None
        return VoiceStatus(
            enabled=self._config.voice_send_enabled,
            dry_run=self._config.voice_send_dry_run,
            tts=self._tts is not None,
            output_devices=tuple(device.name for device in list_output_devices()),
            input_devices=tuple(device.name for device in list_input_devices()),
            button=button,
        )

    def _cable_pair(self) -> tuple[AudioDevice | None, AudioDevice | None]:
        hints_out = _hints(self._config.voice_output_device_hint, "CABLE Input", "CABLE In")
        hints_in = _hints(self._config.voice_input_device_hint, "CABLE Output", "CABLE Out")
        out = find_devices(list_output_devices(), hints_out)
        inp = find_devices(list_input_devices(), hints_in)
        return (out[0] if out else None), (inp[0] if inp else None)

    # ------------------------------------------------------------------ 发送
    def send(self, conversation_id: str, text: str) -> SendResult:
        if not self._config.voice_send_enabled:
            return SendResult(ok=False, detail="voice_send_disabled", declined=True)
        body = (text or "").strip()
        if not body:
            return SendResult(ok=False, detail="voice_text_empty", declined=True)
        if self._tts is None:
            return SendResult(ok=False, detail="voice_tts_unavailable", declined=True)

        out_device, in_device = self._cable_pair()
        if out_device is None or in_device is None:
            LOGGER.warning(
                "语音发送缺少虚拟声卡端点：output=%s input=%s",
                None if out_device is None else out_device.name,
                None if in_device is None else in_device.name,
            )
            return SendResult(ok=False, detail="voice_cable_missing", declined=True)

        try:
            result = self._tts.synthesize(body)
        except TtsError as exc:
            LOGGER.warning("语音合成失败 code=%s retryable=%s", exc.code, exc.retryable)
            return SendResult(ok=False, detail=exc.code, retryable=exc.retryable)

        try:
            info = parse_wav(result.wav)
            check_speakable(
                info,
                min_seconds=self._config.voice_min_seconds,
                max_seconds=self._config.voice_max_seconds,
            )
        except WavError as exc:
            LOGGER.warning("语音音频不合格 code=%s", exc.code)
            return SendResult(ok=False, detail=exc.code, declined=True)

        # 默认麦克风必须真的是 CABLE Output。这一关**放在按按钮之前**：
        # 播完才发现录不到，那时已经按下去并发出了一条没声音的语音。
        loop = loopback_check(
            info.data,
            sample_rate=info.sample_rate,
            channels=info.channels,
            cable_input_index=out_device.index,
            threshold=self._config.voice_loopback_threshold,
        )
        if not loop.ok:
            LOGGER.error(
                "语音回环未通过 reason=%s rms=%.4f（默认麦克风不是 CABLE Output？）",
                loop.reason,
                loop.rms,
            )
            return SendResult(ok=False, detail=f"voice_loopback_{loop.reason}", declined=True)

        if self._config.voice_send_dry_run:
            LOGGER.warning(
                "语音 dry-run：%s 会说 %.1fs（%d 字），回环 rms=%.4f，"
                "端点=%s；**不按按钮、不发消息**。真发请把 "
                "NEXUS_CHANNEL_VOICE_SEND_DRY_RUN 设为 false",
                conversation_id,
                info.seconds,
                len(body),
                loop.rms,
                out_device.name,
            )
            return SendResult(ok=False, detail="voice_dry_run", declined=True)

        if self._config.skip_when_fullscreen:
            safe, why = is_send_safe(skip_fullscreen=True)
            if not safe:
                return SendResult(ok=False, detail=why, skipped=True, retryable=True)

        display = self._sender.resolve_display_name(conversation_id)
        if not display:
            return SendResult(
                ok=False, detail=f"无法解析会话显示名（chat_id={conversation_id}）", retryable=True
            )
        ok_target, target_detail = self._sender.ensure_target(display)
        if not ok_target:
            LOGGER.error("拒绝发语音 → %s：%s", display, target_detail)
            return SendResult(ok=False, detail=f"目标会话校验失败：{target_detail}", retryable=True)

        gui = self._sender.gui
        if gui is None:
            return SendResult(ok=False, detail="发送后端未初始化", retryable=True)

        watermark = self._watermark(conversation_id)
        button = self._voice_button()
        if button is None:
            LOGGER.warning("定位不到「按住说话」按钮，本次不发语音 → %s", display)
            return SendResult(ok=False, detail="voice_button_not_found", declined=True)

        cx = (button[0] + button[2]) // 2
        cy = (button[1] + button[3]) // 2

        def _during() -> None:
            # 微信要先把录音通道打开，开头 0.3~0.5 秒是底噪；
            # 立刻放音会让第一个字被吃掉。
            self._sleep(self._config.voice_lead_seconds)
            play_pcm(
                info.data,
                sample_rate=info.sample_rate,
                channels=info.channels,
                device_index=out_device.index,
                timeout_seconds=info.seconds + 15.0,
            )
            self._sleep(self._config.voice_tail_seconds)

        pressed_at = time.monotonic()
        try:
            pressed = gui.wx_press_hold(cx, cy, during=_during)
        except AudioDeviceError as exc:
            # 播放阶段出错：按钮已经松开，微信那边大概率是一条空/短语音或没发。
            # 按"不确定"处理，绝不重试。
            self.failed += 1
            LOGGER.error("语音播放失败 code=%s", exc.code)
            return SendResult(ok=False, detail=exc.code, retryable=False)
        except Exception as exc:
            self.failed += 1
            LOGGER.error("语音发送异常：%s", exc)
            return SendResult(ok=False, detail=f"语音发送异常：{exc}", retryable=False)
        finally:
            self._sender.restore_foreground()

        if not pressed:
            return SendResult(ok=False, detail="voice_button_not_reachable", retryable=True)

        confirmed = self._confirm(conversation_id, watermark)
        if confirmed is None:
            self.failed += 1
            # 已经按过长按、松开就是一次真实发送动作，只是本地库还没写进来。
            # 重试可能让用户收到两条一样的语音，所以判不可重试。
            LOGGER.error("语音已发出但本地库未确认（请人工核对）→ %s", display)
            return SendResult(ok=False, detail="voice_unconfirmed", retryable=False)

        self.sent += 1
        elapsed = time.monotonic() - pressed_at
        LOGGER.info(
            "已发语音 → %s（%.1fs，rms=%.4f，整段耗时 %.1fs）",
            display,
            info.seconds,
            loop.rms,
            elapsed,
        )
        if elapsed > 30.0:
            # 语音这条路**串行占用出站消费线程**：合成 + 回环 + 长按 + 回采。
            # 超过 30 秒就说明某一步在拖，别的会话的回复会跟着排队。
            LOGGER.warning("语音发送耗时 %.1fs，出站消费被占用过久", elapsed)
        return SendResult(ok=True, detail=f"voice {info.seconds:.1f}s")

    # ------------------------------------------------------------------ 内部
    def _voice_button(self) -> tuple[int, int, int, int] | None:
        uia = self._sender.uia()
        if uia is None:
            return None
        try:
            if not uia.ensure_window(wake=True):
                return None
            raw = uia.voice_button_rect()
        except Exception as exc:
            LOGGER.debug("语音按钮定位失败：%s", exc)
            return None
        if not isinstance(raw, tuple) or len(raw) != 4:
            return None
        return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))

    def _watermark(self, conversation_id: str) -> int:
        db = self._sender.db
        if db is None:
            return 0
        try:
            rows = db.get_messages(conversation_id, limit=1)
        except Exception as exc:
            LOGGER.debug("读水位线失败：%s", exc)
            return 0
        if not rows:
            return 0
        try:
            return int(rows[0].get("sort_seq") or 0)
        except (TypeError, ValueError):
            return 0

    def _confirm(self, conversation_id: str, watermark: int) -> dict[str, Any] | None:
        """按 ``sort_seq`` 水位线等一条自己发的语音。

        ``get_new_messages`` 只看 ``sort_seq > since``，所以不能用"最新一条是
        不是语音"来判断——群里别人发的语音会把判据骗过去。只认**水位线之后
        新增**的行，且类型必须是语音。
        """
        db = self._sender.db
        if db is None:
            return {}
        deadline = time.monotonic() + self._config.voice_verify_timeout
        while time.monotonic() < deadline:
            try:
                rows = db.get_new_messages(conversation_id, since_seq=watermark, limit=20)
            except Exception as exc:
                LOGGER.debug("语音回采失败：%s", exc)
                rows = []
            for row in rows:
                if isinstance(row, dict) and row.get("type") == VOICE_MESSAGE_TYPE:
                    return dict(row)
            self._sleep(0.5)
        return None


def _hints(configured: str, *defaults: str) -> tuple[str, ...]:
    items = tuple(part.strip() for part in (configured or "").split(",") if part.strip())
    return items or tuple(defaults)
