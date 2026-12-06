"""在 Windows 微信私聊中打开录音面板、播放合成语音并提交一次。

打开面板与点击“发送语音”是两个操作。提交前的录音失败应取消草稿；
可能已提交的操作只回读目标会话，结果未知时交由人工核对。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from typing import Any, Protocol
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring

from nexus_channel_wechat.audio_win import (
    AudioDevice,
    AudioDeviceError,
    cable_capture_active,
    check_cable_route,
    find_devices,
    list_input_devices,
    list_output_devices,
    play_pcm,
    temporary_communications_input,
)
from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.foreground import foreground_window, is_send_safe
from nexus_channel_wechat.sender import SendResult
from nexus_channel_wechat.tts import TtsError, TtsResult
from nexus_channel_wechat.wav import WavError, WavInfo, check_speakable, parse_wav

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

    @property
    def ui_lock(self) -> threading.RLock: ...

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
    """在原生录音面板中录制并提交一条语音。"""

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
    def send(
        self,
        conversation_id: str,
        text: str,
        *,
        before_submit: Callable[[], SendResult | None] | None = None,
        stage: Callable[[str], None] | None = None,
    ) -> SendResult:
        if not self._config.voice_send_enabled:
            return SendResult(ok=False, detail="voice_send_disabled", declined=True)
        body = (text or "").strip()
        if not body:
            return SendResult(ok=False, detail="voice_text_empty", declined=True)
        if self._tts is None:
            return SendResult(ok=False, detail="voice_tts_unavailable", declined=True)

        db = self._sender.db
        self_id = str(getattr(db, "wxid", "") or "")
        if not self_id or (self._config.self_wxid and self._config.self_wxid != self_id):
            return SendResult(ok=False, detail="voice_account_unverified", skipped=True)
        display = self._sender.resolve_display_name(conversation_id)
        try:
            if not display or set(db.chat_ids_for_display_name(display)) != {conversation_id}:
                return SendResult(ok=False, detail="voice_target_ambiguous", skipped=True)
        except Exception:
            return SendResult(ok=False, detail="voice_target_unverified", skipped=True)

        out_device, in_device = self._cable_pair()
        if out_device is None or in_device is None:
            LOGGER.warning(
                "语音发送缺少虚拟声卡端点：output=%s input=%s",
                None if out_device is None else out_device.name,
                None if in_device is None else in_device.name,
            )
            return SendResult(ok=False, detail="voice_cable_missing", declined=True)

        try:
            if stage is not None:
                stage("tts_start")
            synthesized = self._tts.synthesize(body)
        except TtsError as exc:
            LOGGER.warning("语音合成失败 code=%s retryable=%s", exc.code, exc.retryable)
            return SendResult(ok=False, detail=exc.code, declined=True)
        if stage is not None:
            stage("tts_returned")

        try:
            info = parse_wav(synthesized.wav)
            check_speakable(
                info,
                min_seconds=self._config.voice_min_seconds,
                max_seconds=self._config.voice_max_seconds,
            )
        except WavError as exc:
            LOGGER.warning("语音音频不合格 code=%s", exc.code)
            return SendResult(ok=False, detail=exc.code, declined=True)
        if stage is not None:
            stage("wav_validated")

        with self._sender.ui_lock:
            switch = (
                temporary_communications_input(in_device.name)
                if self._config.voice_switch_communications and not self._config.voice_send_dry_run
                else nullcontext()
            )
            result: SendResult | None = None
            try:
                with switch:
                    result = self._record(
                        conversation_id,
                        display,
                        self_id,
                        info,
                        out_device,
                        in_device,
                        before_submit,
                        stage,
                    )
                return result
            except AudioDeviceError as exc:
                if result is not None:
                    LOGGER.error("voice.device_restore_failed code=%s", exc.code)
                    return replace(result, detail=exc.code)
                return SendResult(ok=False, detail=exc.code, declined=True)
            finally:
                self._sender.restore_foreground()

    def _record(
        self,
        conversation_id: str,
        display: str,
        self_id: str,
        info: WavInfo,
        out_device: AudioDevice,
        in_device: AudioDevice,
        before_submit: Callable[[], SendResult | None] | None = None,
        stage: Callable[[str], None] | None = None,
    ) -> SendResult:
        if self._config.skip_when_fullscreen:
            safe, why = is_send_safe(skip_fullscreen=True)
            if not safe:
                return SendResult(ok=False, detail=why, skipped=True, retryable=True)

        ok_target, target_detail = self._sender.ensure_target(display)
        if not ok_target:
            LOGGER.error("拒绝发语音 → %s：%s", display, target_detail)
            return SendResult(ok=False, detail=f"目标会话校验失败：{target_detail}", skipped=True)

        gui = self._sender.gui
        if gui is None:
            return SendResult(ok=False, detail="发送后端未初始化", retryable=True)

        watermark = self._watermark(conversation_id)
        if watermark is None:
            return SendResult(ok=False, detail="voice_watermark_unavailable", declined=True)
        button = self._voice_button()
        if button is None:
            LOGGER.warning("定位不到「按住说话」按钮，本次不发语音 → %s", display)
            return SendResult(ok=False, detail="voice_button_not_found", declined=True)

        uia = self._sender.uia()
        if uia is None or uia.current_chat() != display or foreground_window()[0] != gui.main_hwnd:
            return SendResult(ok=False, detail="voice_target_changed", skipped=True)
        try:
            if uia.voice_control("cancel") or cable_capture_active(in_device.name, gui.pid):
                return SendResult(ok=False, detail="voice_capture_already_active", skipped=True)
        except AudioDeviceError as exc:
            return SendResult(ok=False, detail=exc.code, declined=True)
        loop = check_cable_route(out_device.index, self._config.voice_loopback_threshold)
        if not loop.ok:
            LOGGER.warning("语音回环未通过 reason=%s rms=%.4f", loop.reason, loop.rms)
            return SendResult(ok=False, detail=f"voice_loopback_{loop.reason}", declined=True)
        if self._config.voice_send_dry_run:
            return SendResult(ok=False, detail="voice_dry_run", declined=True)

        pressed_at = time.monotonic()
        started = time.time()
        submitting = False
        try:
            if not uia.click_voice_control("open", display):
                return SendResult(ok=False, detail="voice_button_not_reachable", skipped=True)
            deadline = time.monotonic() + 3.0
            while not (uia.voice_control("send") and cable_capture_active(in_device.name, gui.pid)):
                if time.monotonic() >= deadline:
                    raise AudioDeviceError("voice_recording_not_observed")
                self._sleep(0.05)
            if stage is not None:
                stage("capture_active")
            if foreground_window()[0] != gui.main_hwnd:
                raise AudioDeviceError("voice_recording_focus_lost")
            self._sleep(self._config.voice_lead_seconds)
            play_pcm(
                info.data,
                sample_rate=info.sample_rate,
                channels=info.channels,
                device_index=out_device.index,
                timeout_seconds=info.seconds + 5.0,
            )
            self._sleep(self._config.voice_tail_seconds)
            if not cable_capture_active(in_device.name, gui.pid):
                raise AudioDeviceError("voice_capture_interrupted")
            if before_submit is not None:
                decline = before_submit()
                if decline is not None:
                    if self._cancel_recording(uia, display):
                        return decline
                    return SendResult(ok=False, detail="voice_cancel_unconfirmed", retryable=False)
            submitting = True
            if not uia.click_voice_control("send", display):
                submitting = False
                raise AudioDeviceError("voice_submit_control_unavailable")
        except Exception as exc:
            detail = exc.code if isinstance(exc, AudioDeviceError) else "voice_recorder_error"
            self.failed += 1
            LOGGER.warning("语音录制或提交失败 detail=%s submitting=%s", detail, submitting)
            if not submitting and self._cancel_recording(uia, display):
                return SendResult(ok=False, detail=detail, declined=True)
            return SendResult(ok=False, detail=detail, retryable=False)

        released = time.time()
        if stage is not None:
            stage("submitted")
        confirmed = self._confirm(
            conversation_id, watermark, self_id, started, released, info.seconds
        )
        if confirmed is None:
            self.failed += 1
            LOGGER.error("语音已提交，本地库未确认（请人工核对）→ %s", display)
            return SendResult(ok=False, detail="voice_unconfirmed", retryable=False)

        self.sent += 1
        if stage is not None:
            stage("confirmed")
        elapsed = time.monotonic() - pressed_at
        LOGGER.info(
            "已回采语音 → %s（%.1fs，sort_seq=%s，发送及回采 %.1fs）",
            display,
            info.seconds,
            confirmed["sort_seq"],
            elapsed,
        )
        if elapsed > 30.0:
            LOGGER.warning("语音发送耗时 %.1fs，出站消费被占用过久", elapsed)
        return SendResult(ok=True, confirmed=True, detail=f"voice {info.seconds:.1f}s")

    # ------------------------------------------------------------------ 内部
    def _cancel_recording(self, uia: Any, display: str) -> bool:
        try:
            if not uia.click_voice_control("cancel", display):
                return False
            for _ in range(10):
                if uia.voice_control("cancel") is None and uia.voice_button_rect() is not None:
                    return True
                self._sleep(0.05)
        except Exception:
            LOGGER.exception("无法确认语音草稿是否已取消")
        return False

    def _voice_button(self) -> tuple[int, int, int, int] | None:
        uia = self._sender.uia()
        if uia is None:
            return None
        try:
            if not uia.ensure_window(wake=False):
                return None
            raw = uia.voice_button_rect()
        except Exception as exc:
            LOGGER.debug("语音按钮定位失败：%s", exc)
            return None
        if not isinstance(raw, tuple) or len(raw) != 4:
            return None
        return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))

    def _watermark(self, conversation_id: str) -> int | None:
        db = self._sender.db
        if db is None:
            return None
        try:
            rows = db.get_messages(conversation_id, limit=1)
        except Exception as exc:
            LOGGER.debug("读水位线失败：%s", exc)
            return None
        if not rows:
            return None
        try:
            value = int(rows[0]["sort_seq"])
            return value if value > 0 else None
        except (KeyError, TypeError, ValueError):
            return None

    def _confirm(
        self,
        conversation_id: str,
        watermark: int,
        self_id: str,
        started: float,
        released: float,
        seconds: float,
    ) -> dict[str, Any] | None:
        """按 ``sort_seq`` 水位线等一条自己发的语音。

        ``get_new_messages`` 只看 ``sort_seq > since``，所以不能用"最新一条是
        不是语音"来判断——群里别人发的语音会把判据骗过去。只认**水位线之后
        新增**的行，且类型必须是语音。
        """
        db = self._sender.db
        if db is None:
            return None
        deadline = time.monotonic() + self._config.voice_verify_timeout
        while time.monotonic() < deadline:
            try:
                rows = db.get_new_messages(conversation_id, since_seq=watermark, limit=100)
            except Exception as exc:
                LOGGER.debug("语音回采失败：%s", exc)
                rows = []
            if len(rows) >= 100:
                return None  # Readback is incomplete; uniqueness cannot be determined.
            candidates = []
            for row in rows:
                if row.get("type") != VOICE_MESSAGE_TYPE or row.get("sender_username") != self_id:
                    continue
                try:
                    if int(row["sort_seq"]) > watermark and int(started) <= int(
                        row["create_time"]
                    ) <= min(
                        int(time.time()) + 1, int(released + self._config.voice_verify_timeout)
                    ):
                        candidates.append(row)
                except (KeyError, TypeError, ValueError):
                    return None
            if len(candidates) > 1:
                return None
            if candidates:
                duration = _voice_seconds(candidates[0].get("content"))
                if (
                    duration is not None
                    and seconds - 0.5 <= duration <= max(seconds, released - started) + 1.0
                ):
                    return dict(candidates[0])
            self._sleep(0.5)
        return None


def _voice_seconds(content: object) -> float | None:
    if not isinstance(content, str) or len(content) > 64_000:
        return None
    try:
        root = fromstring(content)
        voice = root if root.tag == "voicemsg" else root.find("voicemsg")
        return int(voice.attrib["voicelength"]) / 1000 if voice is not None else None
    except (ParseError, DefusedXmlException, ValueError, KeyError, OverflowError):
        return None


def _hints(configured: str, *defaults: str) -> tuple[str, ...]:
    items = tuple(part.strip() for part in (configured or "").split(",") if part.strip())
    return items or tuple(defaults)
