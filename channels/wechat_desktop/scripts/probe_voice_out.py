"""检查语音出站，并为 Windows 通道准备录音设备。

可先生成固定试听件，再按需要检查设备：

```powershell
uv run python scripts/probe_voice_out.py status
uv run python scripts/probe_voice_out.py say --text "今天想吃火锅" --out .state/say.wav
uv run python scripts/probe_voice_out.py audition
uv run python scripts/probe_voice_out.py loopback --wav .state/say.wav
uv run python scripts/probe_voice_out.py dry --chat "测试联系人的微信号" --text "在吗"
uv run python scripts/probe_voice_out.py send --chat "测试联系人的微信号" --text "在吗" --yes
```

``prepare-cable`` 供启动批处理调用，校准 Windows 默认录音设备。
``status`` / ``say`` / ``loopback`` 不碰微信界面；``dry`` 只走到「按钮定位」
就停；只有 ``send`` 会真的按住说话并发出消息。

纪律（与文档一致，脚本自己守）：

* 打开微信录音面板后通过面板的发送按钮提交；
* 播放使用指定线缆，录音使用 Windows 默认的 CABLE Output；
* 一次运行最多发一条，失败**不重试**；
* ``send`` 必须显式带 ``--yes``，并且打印确认清单。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from nexus_channel_wechat.audio_win import (
    AudioDeviceError,
    device_hints,
    ensure_cable_capture_defaults,
    find_devices,
    list_input_devices,
    list_output_devices,
    loopback_check,
)
from nexus_channel_wechat.config import DOUBAO_DEFAULT_SPEAKER, ChannelConfig
from nexus_channel_wechat.contact_lookup import exact_contact_matches
from nexus_channel_wechat.foreground import foreground_window
from nexus_channel_wechat.sender import UiaSender, build_sender
from nexus_channel_wechat.tts import TtsError
from nexus_channel_wechat.tts_provider import build_tts, voice_description
from nexus_channel_wechat.voice_out import VoiceSender
from nexus_channel_wechat.wav import WavError, check_speakable, parse_wav

CHANNEL_ROOT = Path(__file__).resolve().parents[1]


def _load_env() -> None:
    """与通道进程读同一份 ``.env``。

    不复刻那套查找逻辑，直接调 ``__main__._load_env_file``——探针与生产读到
    不同的配置是最难查的一类问题（"配置里明明写了"）。
    """
    from nexus_channel_wechat.__main__ import _load_env_file

    path = _load_env_file()
    print(f"配置文件：{path or '（未找到 .env）'}")


def _config() -> ChannelConfig:
    return ChannelConfig.from_env()


def cmd_prepare_cable(config: ChannelConfig) -> int:
    if not config.voice_send_enabled or config.send_backend != "uia":
        return 0
    hints = device_hints(config.voice_input_device_hint, "CABLE Output", "CABLE Out")
    inputs = find_devices(list_input_devices(), hints)
    if len(inputs) != 1:
        raise AudioDeviceError("cable_capture_ambiguous" if inputs else "cable_capture_missing")
    name, changed = ensure_cable_capture_defaults(inputs[0].name)
    status = "已切换至" if changed else "已指向"
    print(f"[OK] Windows 默认录音（普通、媒体、通信）{status} {name}")
    return 0


def _pair(config: ChannelConfig):
    out = find_devices(
        list_output_devices(),
        tuple(h.strip() for h in config.voice_output_device_hint.split(",") if h.strip()),
    )
    inp = find_devices(
        list_input_devices(),
        tuple(h.strip() for h in config.voice_input_device_hint.split(",") if h.strip()),
    )
    return (out[0] if out else None), (inp[0] if inp else None)


def cmd_status(config: ChannelConfig, *, probe_ui: bool = False) -> int:
    print("== 输出设备 ==")
    for device in list_output_devices():
        print(f"  [{device.index}] {device.name}")
    print("== 输入设备 ==")
    for device in list_input_devices():
        print(f"  [{device.index}] {device.name}")
    out_device, in_device = _pair(config)
    out_hints = tuple(h.strip() for h in config.voice_output_device_hint.split(",") if h.strip())
    in_hints = tuple(h.strip() for h in config.voice_input_device_hint.split(",") if h.strip())
    print("CABLE 输出候选:", [d.name for d in find_devices(list_output_devices(), out_hints)])
    print("CABLE 输入候选:", [d.name for d in find_devices(list_input_devices(), in_hints)])
    print("实际选中（播放用）:", out_device)
    print("实际选中（录音用）:", in_device)
    if out_device is not None and in_device is not None:
        print(
            "提示：候选多于一个说明机器上装了多套 VB-CABLE（A+B / 16Ch）。"
            "协议对不上时回环会静音，请在配置里把 *DeviceHint 写成唯一能匹配的名字。"
        )
    hwnd, exe, title = foreground_window()
    print(f"前台窗口: hwnd={hwnd} exe={exe or '-'} title={title or '-'}")
    print(f"语音发送开关: enabled={config.voice_send_enabled} dry_run={config.voice_send_dry_run}")
    try:
        build_tts(config, warmup_local=False).close()
        readiness = "已配置"
    except TtsError as exc:
        readiness = exc.code
    print(f"TTS 配置: {voice_description(config)} status={readiness}（实际合成由 say 验证）")
    if probe_ui:
        # **会动窗口**：ensure_window(wake=True) 会把微信带到前台。
        # 所以默认不跑，只有人明确加 --probe-ui 才做。
        try:
            uia_config = replace(config, send_backend="uia")
            sender = build_sender(uia_config)
            if isinstance(sender, UiaSender):
                sender.start()
                voice = VoiceSender(uia_config, sender)
                status = voice.status(probe_ui=True)
                print("「按住说话」按钮矩形:", status.button)
                sender.close()
                if status.button is None:
                    print(
                        "定位不到「按住说话」按钮：可能当前会话不是聊天页、"
                        "或 UIA 树没物化（先跑一次通道启动，让它热激活 accessibility gate）。"
                    )
        except Exception as exc:
            print(f"UIA 自检失败: {type(exc).__name__}: {exc}")
            return 1
    return 0 if (out_device and in_device and readiness == "已配置") else 3


def cmd_say(config: ChannelConfig, text: str, out: Path) -> int:
    try:
        with contextlib.closing(build_tts(config)) as tts:
            result = tts.synthesize(text)
    except TtsError as exc:
        print(f"合成失败: {exc.code} retryable={exc.retryable}")
        return 1
    info = parse_wav(result.wav)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(info.to_wav())
    print(f"已写入 {out}（{result.voice}，{info.seconds:.2f}s，{info.sample_rate}Hz）")
    return 0


def cmd_audition(config: ChannelConfig, out: Path) -> int:
    phrases = ("哪家的？我记一下。", "我哪儿圆了？你再看看。", "那我陪你待会儿。")
    config = replace(
        config, voice_tts_provider="doubao", voice_doubao_speaker=DOUBAO_DEFAULT_SPEAKER
    )
    with contextlib.closing(build_tts(config)) as tts:
        if out.exists():
            print(f"试听目录已存在，请选新目录以保留原样音：{out}")
            return 2
        revision = "unknown"
        if git := shutil.which("git"):
            revision = (
                subprocess.run(  # noqa: S603 - resolved git executable and fixed arguments
                    [git, "rev-parse", "HEAD"],
                    cwd=CHANNEL_ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                ).stdout.strip()
                or "unknown"
            )
        samples = []
        out.mkdir(parents=True)
        for index, phrase in enumerate(phrases, 1):
            for take in (1, 2):
                started = time.monotonic()
                try:
                    result = tts.synthesize(phrase)
                except TtsError:
                    if not samples:
                        out.rmdir()
                    raise
                elapsed = time.monotonic() - started
                info = parse_wav(result.wav)
                filename = f"{index}-{take}.wav"
                (out / filename).write_bytes(result.wav)
                samples.append(
                    {
                        "file": filename,
                        "text": phrase,
                        "speaker": result.voice,
                        "model": result.model,
                        "sample_rate": info.sample_rate,
                        "channels": info.channels,
                        "bits": info.bits,
                        "duration_s": info.seconds,
                        "elapsed_s": round(elapsed, 3),
                    }
                )
                (out / "manifest.json").write_text(
                    json.dumps(
                        {"revision": revision, "provider": "doubao", "samples": samples},
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                print(f"{out / filename}（{info.seconds:.2f}s）")
    return 0


def cmd_loopback(config: ChannelConfig, path: Path) -> int:
    out_device, _ = _pair(config)
    if out_device is None:
        print("找不到 CABLE 输出端点，无法回环")
        return 3
    info = parse_wav(path.read_bytes())
    try:
        check_speakable(info, min_seconds=0.2, max_seconds=60)
    except WavError as exc:
        print(f"音频不合格: {exc.code}")
        return 1
    result = loopback_check(
        info.data,
        sample_rate=info.sample_rate,
        channels=info.channels,
        cable_input_index=out_device.index,
        threshold=config.voice_loopback_threshold,
    )
    print(
        f"回环（系统默认麦克风）: ok={result.ok} reason={result.reason} rms={result.rms:.5f} "
        f"（阈值 {config.voice_loopback_threshold}）"
    )
    _, in_device = _pair(config)
    if in_device is not None:
        direct = loopback_check(
            info.data,
            sample_rate=info.sample_rate,
            channels=info.channels,
            cable_input_index=out_device.index,
            record_device_index=in_device.index,
            threshold=config.voice_loopback_threshold,
        )
        print(
            f"回环（直接录 CABLE Output）: ok={direct.ok} reason={direct.reason} "
            f"rms={direct.rms:.5f}"
        )
        if not direct.ok:
            print(
                "直接录 CABLE Output 也没声音：虚拟线缆本身没通（装了两套对不上、"
                "或驱动没装好），先修线缆再看麦克风。"
            )
        elif not result.ok:
            print("线缆是通的，但**系统默认麦克风不是 CABLE Output**——微信录不到我们的声音。")
    return 0 if result.ok else 1


def _voice_sender(
    config: ChannelConfig, resources: contextlib.ExitStack, *, force_dry_run: bool
) -> tuple[VoiceSender, UiaSender]:
    tts = resources.enter_context(contextlib.closing(build_tts(config)))
    uia_config = replace(config, send_backend="uia")
    sender = build_sender(uia_config)
    if not isinstance(sender, UiaSender):
        raise SystemExit("uia 发送后端未就绪")
    sender.start()
    effective = replace(uia_config, voice_send_enabled=True, voice_send_dry_run=force_dry_run)
    voice = VoiceSender(effective, sender, tts=tts)
    return voice, sender


def cmd_dry(config: ChannelConfig, chat: str, text: str) -> int:
    with contextlib.ExitStack() as resources:
        voice, sender = _voice_sender(config, resources, force_dry_run=True)
        resources.callback(sender.close)
        chat_id = _direct_chat_id(sender, chat)
        result = voice.send(chat_id, text)
    print(f"结果: ok={result.ok} detail={result.detail} declined={result.declined}")
    return 0 if result.detail == "voice_dry_run" else 1


def _direct_chat_id(sender: UiaSender, query: str) -> str:
    matches = exact_contact_matches(sender.db, query)
    if len(matches) != 1 or matches[0].kind != "direct":
        raise SystemExit("目标未唯一匹配普通私聊")
    return matches[0].chat_id


def cmd_send(config: ChannelConfig, chat: str, text: str, *, yes: bool) -> int:
    if not yes:
        print("真发需显式加 --yes。探针会在目标私聊的录音面板提交一条语音。")
        return 2
    if config.voice_send_dry_run:
        print(
            "配置里 NEXUS_CHANNEL_VOICE_SEND_DRY_RUN=true。"
            "探针会临时按 dry_run=false 执行这一次；确认这正是你要的。"
        )
    print("发送前确认清单：")
    print("  1. 微信已登录，且当前**不是**正在录音/通话；")
    print("  2. 默认录音和默认通信录音设备均为 CABLE Output；")
    print("  3. 目标会话就是 --chat 指定的那个；")
    print("  4. 人就在旁边，能看到窗口发生什么。")
    with contextlib.ExitStack() as resources:
        voice, sender = _voice_sender(config, resources, force_dry_run=False)
        resources.callback(sender.close)
        result = voice.send(_direct_chat_id(sender, chat), text)
    print(f"结果: ok={result.ok} detail={result.detail} retryable={result.retryable}")
    if not result.ok and result.retryable is False and result.detail == "voice_unconfirmed":
        print("已发出但本地库未确认：请人工看微信窗口，**不要重跑本命令**。")
    return 0 if result.ok else 1


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    _load_env()
    parser = argparse.ArgumentParser(description="语音出站探针")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("prepare-cable", help="将默认录音角色设为通道选用的 CABLE Output")
    status_parser = sub.add_parser("status", help="只读：设备、前台窗口、开关")
    status_parser.add_argument(
        "--probe-ui",
        action="store_true",
        help="额外做一次 UIA 自检（**会把微信带到前台**，默认不做）",
    )

    say = sub.add_parser("say", help="只做 TTS，不播放")
    say.add_argument("--text", required=True)
    say.add_argument("--out", default=str(CHANNEL_ROOT / ".state" / "say.wav"))

    audition = sub.add_parser("audition", help="用萌丫头 2.0 合成三句各两次，保存原始 WAV")
    audition.add_argument("--out", type=Path, help="新的试听目录")
    loop = sub.add_parser("loopback", help="播放到 CABLE Input 并从默认麦克风录音")
    loop.add_argument("--wav", required=True)

    dry = sub.add_parser("dry", help="走完整闸门但不按按钮")
    dry.add_argument("--chat", required=True)
    dry.add_argument("--text", required=True)

    send = sub.add_parser("send", help="真发一条语音（需 --yes）")
    send.add_argument("--chat", required=True)
    send.add_argument("--text", required=True)
    send.add_argument("--yes", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "audition":
        config = ChannelConfig.from_env(
            {**os.environ, "NEXUS_CHANNEL_VOICE_TTS_PROVIDER": "doubao"}
        )
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        return cmd_audition(config, args.out or CHANNEL_ROOT / ".state" / "auditions" / stamp)
    config = _config()
    if args.command == "prepare-cable":
        return cmd_prepare_cable(config)
    if args.command == "status":
        return cmd_status(config, probe_ui=args.probe_ui)
    if args.command == "say":
        return cmd_say(config, args.text, Path(args.out))
    if args.command == "loopback":
        return cmd_loopback(config, Path(args.wav))
    if args.command == "dry":
        return cmd_dry(config, args.chat, args.text)
    if args.command == "send":
        return cmd_send(config, args.chat, args.text, yes=args.yes)
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except TtsError as exc:
        print(f"语音合成失败：{exc.code}")
        raise SystemExit(1) from exc
    except WavError as exc:
        print(f"WAV 不合格: {exc.code}")
        raise SystemExit(1) from exc
    except AudioDeviceError as exc:
        print(f"音频设备错误: {exc.code}")
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        os._exit(130)
