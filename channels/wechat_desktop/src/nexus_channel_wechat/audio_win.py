"""Windows 音频（winmm）最小封装：列设备、播一段 PCM、录一段 PCM。

为什么不用 sounddevice / pyaudio：这里是「发一条微信语音」这条一次性的
低频路径，多一个需要 PortAudio DLL 的依赖，就多一个装不上、版本冲突、
CI 跑不了的失败面。winmm 是系统自带，ctypes 直调即可。

三条使用约束：

* **只播到指定设备**（CABLE Input）。绝不动系统默认播放设备——那会把
  用户正在听的音乐切走。
* 启动可将默认录音设备设为 CABLE Output。经授权试运行可临时切换通信角色。
* 每个句柄都有 ``finally`` 关闭。音频句柄泄漏的症状是「第二次发送没声音」，
  比报错难查得多。
"""

from __future__ import annotations

import ctypes
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

import numpy as np
import pythoncom  # type: ignore[import-untyped]
from pycaw.api.audiopolicy import IAudioSessionControl2
from pycaw.constants import DEVICE_STATE, EDataFlow, ERole
from pycaw.utils import AudioUtilities

WAVE_FORMAT_PCM = 1
WAVE_MAPPER = 0xFFFFFFFF
MAXPNAMELEN = 32
WHDR_DONE = 0x00000001
MMSYSERR_NOERROR = 0

_MMSYSERR_HINTS = {
    2: "bad_device_id",
    4: "not_enabled",
    5: "allocated",
    8: "invalid_handle",
    11: "not_supported",
}

_winmm = ctypes.WinDLL("winmm", use_last_error=True)


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p),
        ("dwBufferLength", wintypes.DWORD),
        ("dwBytesRecorded", wintypes.DWORD),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", wintypes.DWORD),
        ("dwLoops", wintypes.DWORD),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_void_p),
    ]


#: 注意字段顺序：**szPname 在 vDriverVersion 之后**，dwFormats 在名字之后。
#: 按 SDK 头文件（mmsystem.h）的 ``WAVEOUTCAPSW`` / ``WAVEINCAPSW`` 抄，
#: 而不是按"名字放最后"的直觉写——写错的症状是拿到的设备名整体左移一个字符
#: （实测 ``Realtek(R) Audio)`` 而不是 ``扬声器 (Realtek(R) Audio)``），
#: 而 ``sizeof`` 恰好还是 84，不会报错。
class WAVEOUTCAPS(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD),
        ("wPid", wintypes.WORD),
        ("vDriverVersion", wintypes.UINT),
        ("szPname", wintypes.WCHAR * 32),
        ("dwFormats", wintypes.DWORD),
        ("wChannels", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("dwSupport", wintypes.DWORD),
    ]


class WAVEINCAPS(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD),
        ("wPid", wintypes.WORD),
        ("vDriverVersion", wintypes.UINT),
        ("szPname", wintypes.WCHAR * 32),
        ("dwFormats", wintypes.DWORD),
        ("wChannels", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
    ]


_winmm.waveOutGetNumDevs.restype = wintypes.UINT
_winmm.waveOutGetDevCapsW.argtypes = [
    ctypes.c_size_t,
    ctypes.POINTER(WAVEOUTCAPS),
    wintypes.UINT,
]
_winmm.waveOutGetDevCapsW.restype = wintypes.UINT
_winmm.waveOutOpen.argtypes = [
    ctypes.POINTER(ctypes.c_void_p),
    wintypes.UINT,
    ctypes.POINTER(WAVEFORMATEX),
    ctypes.c_size_t,
    ctypes.c_size_t,
    wintypes.DWORD,
]
_winmm.waveOutOpen.restype = wintypes.UINT
_winmm.waveOutPrepareHeader.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(WAVEHDR),
    wintypes.UINT,
]
_winmm.waveOutPrepareHeader.restype = wintypes.UINT
_winmm.waveOutWrite.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), wintypes.UINT]
_winmm.waveOutWrite.restype = wintypes.UINT
_winmm.waveOutUnprepareHeader.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(WAVEHDR),
    wintypes.UINT,
]
_winmm.waveOutUnprepareHeader.restype = wintypes.UINT
_winmm.waveOutClose.argtypes = [ctypes.c_void_p]
_winmm.waveOutClose.restype = wintypes.UINT
_winmm.waveOutReset.argtypes = [ctypes.c_void_p]

_winmm.waveInGetNumDevs.restype = wintypes.UINT
_winmm.waveInGetDevCapsW.argtypes = [
    ctypes.c_size_t,
    ctypes.POINTER(WAVEINCAPS),
    wintypes.UINT,
]
_winmm.waveInGetDevCapsW.restype = wintypes.UINT
_winmm.waveInOpen.argtypes = [
    ctypes.POINTER(ctypes.c_void_p),
    wintypes.UINT,
    ctypes.POINTER(WAVEFORMATEX),
    ctypes.c_size_t,
    ctypes.c_size_t,
    wintypes.DWORD,
]
_winmm.waveInOpen.restype = wintypes.UINT
_winmm.waveInPrepareHeader.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(WAVEHDR),
    wintypes.UINT,
]
_winmm.waveInPrepareHeader.restype = wintypes.UINT
_winmm.waveInAddBuffer.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), wintypes.UINT]
_winmm.waveInAddBuffer.restype = wintypes.UINT
_winmm.waveInStart.argtypes = [ctypes.c_void_p]
_winmm.waveInStart.restype = wintypes.UINT
_winmm.waveInStop.argtypes = [ctypes.c_void_p]
_winmm.waveInReset.argtypes = [ctypes.c_void_p]
_winmm.waveInUnprepareHeader.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(WAVEHDR),
    wintypes.UINT,
]
_winmm.waveInUnprepareHeader.restype = wintypes.UINT
_winmm.waveInClose.argtypes = [ctypes.c_void_p]
_winmm.waveInClose.restype = wintypes.UINT


class AudioDeviceError(Exception):
    """``code`` 是闭集机器码。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, kw_only=True)
class AudioDevice:
    index: int
    name: str


def _hint(code: int) -> str:
    return _MMSYSERR_HINTS.get(code, f"mm_error_{code}")


def list_output_devices() -> tuple[AudioDevice, ...]:
    devices: list[AudioDevice] = []
    for index in range(int(_winmm.waveOutGetNumDevs())):
        caps = WAVEOUTCAPS()
        if _winmm.waveOutGetDevCapsW(index, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
            devices.append(AudioDevice(index=index, name=str(caps.szPname)))
    return tuple(devices)


def list_input_devices() -> tuple[AudioDevice, ...]:
    devices: list[AudioDevice] = []
    for index in range(int(_winmm.waveInGetNumDevs())):
        caps = WAVEINCAPS()
        if _winmm.waveInGetDevCapsW(index, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
            devices.append(AudioDevice(index=index, name=str(caps.szPname)))
    return tuple(devices)


def find_device(devices: tuple[AudioDevice, ...], hint: str) -> AudioDevice | None:
    """按名字子串找设备，**不区分大小写**。

    找不到就返回 None（调用方退回文字），不做「猜一个最像的」——
    往错误设备播一条语音的后果是用户手机响了却什么都没收到。
    """
    matches = find_devices(devices, (hint,))
    return matches[0] if matches else None


def find_devices(
    devices: tuple[AudioDevice, ...], hints: tuple[str, ...]
) -> tuple[AudioDevice, ...]:
    """按 ``hints`` 的优先级返回所有匹配设备（同一 hint 内保持系统顺序）。

    为什么要支持多个别名：MME 的 ``waveOutGetDevCaps`` 把设备名截断到 31 个
    字符，装机后的实际名字可能是 ``CABLE Input (VB-Audio Virtual``，
    也可能被用户改名成 ``CABLE In 16 Ch (...)``。别名表放在配置里，
    改名字不需要改代码。
    """
    found: list[AudioDevice] = []
    for hint in hints:
        needle = (hint or "").strip().lower()
        if not needle:
            continue
        for device in devices:
            if needle in device.name.lower() and device not in found:
                found.append(device)
    return tuple(found)


def device_hints(configured: str, *defaults: str) -> tuple[str, ...]:
    items = tuple(part.strip() for part in (configured or "").split(",") if part.strip())
    return items or defaults


def ensure_cable_capture_defaults(device_name: str) -> tuple[str, bool]:
    """Align the three Windows capture roles with the selected WinMM cable."""
    pythoncom.CoInitialize()
    try:
        capture = EDataFlow.eCapture.value
        wanted = device_name.strip().casefold()
        devices = AudioUtilities.GetAllDevices(capture, DEVICE_STATE.ACTIVE.value)
        cables = [
            device
            for device in devices
            if wanted
            and isinstance(name := device.FriendlyName, str)
            and name.casefold().startswith(wanted)
            and "cable" in name.casefold()
        ]
        if len(cables) != 1:
            raise AudioDeviceError("cable_capture_ambiguous" if cables else "cable_capture_missing")
        cable = cables[0]
        cable_id = cable.id
        cable_name = str(cable.FriendlyName)
        enumerator = AudioUtilities.GetDeviceEnumerator()

        def default_id(role: ERole) -> str:
            return str(enumerator.GetDefaultAudioEndpoint(capture, role.value).GetId())

        previous = {
            role: default_id(role)
            for role in (ERole.eConsole, ERole.eMultimedia, ERole.eCommunications)
        }
        roles = [role for role, device_id in previous.items() if device_id != cable_id]
        if not roles:
            return cable_name, False
        try:
            AudioUtilities.SetDefaultDevice(cable_id, roles)
            if any(default_id(role) != cable_id for role in previous):
                raise AudioDeviceError("cable_capture_switch_unverified")
        except Exception as exc:
            restored = True
            for role in roles:
                try:
                    if default_id(role) == cable_id:
                        AudioUtilities.SetDefaultDevice(previous[role], [role])
                        restored &= default_id(role) == previous[role]
                except Exception:
                    restored = False
            code = "cable_capture_switch_failed" if restored else "cable_capture_restore_failed"
            raise AudioDeviceError(code) from exc
        return cable_name, True
    except AudioDeviceError:
        raise
    except Exception as exc:
        raise AudioDeviceError("cable_capture_unavailable") from exc
    finally:
        pythoncom.CoUninitialize()


def rms(pcm: bytes) -> float:
    """16-bit PCM 的归一化 RMS（0~1）。"""
    if not pcm:
        return 0.0
    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float64)
    if samples.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(samples * samples)) / 32768.0)


def _format(sample_rate: int, channels: int, bits: int = 16) -> WAVEFORMATEX:
    block = channels * bits // 8
    return WAVEFORMATEX(
        wFormatTag=WAVE_FORMAT_PCM,
        nChannels=channels,
        nSamplesPerSec=sample_rate,
        nAvgBytesPerSec=sample_rate * block,
        nBlockAlign=block,
        wBitsPerSample=bits,
        cbSize=0,
    )


def play_pcm(
    pcm: bytes,
    *,
    sample_rate: int,
    channels: int,
    device_index: int,
    timeout_seconds: float = 30.0,
) -> float:
    """把 PCM 播到指定输出设备，阻塞到播完。返回实际耗时（秒）。

    设备序号直接用 ``list_output_devices()`` 里那个 ``index``；调用方必须先
    用 :func:`find_device` 确认它就是 CABLE Input。
    """
    if not pcm:
        raise AudioDeviceError("audio_empty")
    fmt = _format(sample_rate, channels)
    handle = ctypes.c_void_p()
    code = int(
        _winmm.waveOutOpen(
            ctypes.byref(handle),
            device_index,
            ctypes.byref(fmt),
            0,
            0,
            0,
        )
    )
    if code != MMSYSERR_NOERROR:
        raise AudioDeviceError(f"wave_out_open_{_hint(code)}")

    buffer = ctypes.create_string_buffer(pcm, len(pcm))
    header = WAVEHDR()
    header.lpData = ctypes.cast(buffer, ctypes.c_void_p)
    header.dwBufferLength = len(pcm)
    prepared = False
    started = time.monotonic()
    try:
        code = int(_winmm.waveOutPrepareHeader(handle, ctypes.byref(header), ctypes.sizeof(header)))
        if code != MMSYSERR_NOERROR:
            raise AudioDeviceError(f"wave_out_prepare_{_hint(code)}")
        prepared = True
        code = int(_winmm.waveOutWrite(handle, ctypes.byref(header), ctypes.sizeof(header)))
        if code != MMSYSERR_NOERROR:
            raise AudioDeviceError(f"wave_out_write_{_hint(code)}")
        deadline = started + max(1.0, timeout_seconds)
        while not (header.dwFlags & WHDR_DONE):
            if time.monotonic() > deadline:
                raise AudioDeviceError("wave_out_timeout")
            time.sleep(0.02)
    finally:
        if prepared:
            _winmm.waveOutUnprepareHeader(handle, ctypes.byref(header), ctypes.sizeof(header))
        _winmm.waveOutClose(handle)
    return time.monotonic() - started


def record_pcm(
    seconds: float,
    *,
    sample_rate: int = 24000,
    channels: int = 1,
    device_index: int = WAVE_MAPPER,
    timeout_seconds: float = 20.0,
) -> bytes:
    """从指定输入设备录一段，阻塞到录满。``WAVE_MAPPER`` = 系统默认麦克风。"""
    want = int(max(0.05, seconds) * sample_rate) * channels * 2
    fmt = _format(sample_rate, channels)
    handle = ctypes.c_void_p()
    code = int(_winmm.waveInOpen(ctypes.byref(handle), device_index, ctypes.byref(fmt), 0, 0, 0))
    if code != MMSYSERR_NOERROR:
        raise AudioDeviceError(f"wave_in_open_{_hint(code)}")

    buffer = ctypes.create_string_buffer(want)
    header = WAVEHDR()
    header.lpData = ctypes.cast(buffer, ctypes.c_void_p)
    header.dwBufferLength = want
    prepared = False
    try:
        code = int(_winmm.waveInPrepareHeader(handle, ctypes.byref(header), ctypes.sizeof(header)))
        if code != MMSYSERR_NOERROR:
            raise AudioDeviceError(f"wave_in_prepare_{_hint(code)}")
        prepared = True
        code = int(_winmm.waveInAddBuffer(handle, ctypes.byref(header), ctypes.sizeof(header)))
        if code != MMSYSERR_NOERROR:
            raise AudioDeviceError(f"wave_in_add_buffer_{_hint(code)}")
        code = int(_winmm.waveInStart(handle))
        if code != MMSYSERR_NOERROR:
            raise AudioDeviceError(f"wave_in_start_{_hint(code)}")
        deadline = time.monotonic() + max(1.0, timeout_seconds)
        while header.dwBytesRecorded < want and not (header.dwFlags & WHDR_DONE):
            if time.monotonic() > deadline:
                break
            time.sleep(0.02)
        recorded = int(header.dwBytesRecorded)
    finally:
        _winmm.waveInStop(handle)
        _winmm.waveInReset(handle)
        if prepared:
            _winmm.waveInUnprepareHeader(handle, ctypes.byref(header), ctypes.sizeof(header))
        _winmm.waveInClose(handle)
    return bytes(buffer.raw[:recorded])


@dataclass(frozen=True, kw_only=True)
class LoopbackResult:
    ok: bool
    reason: str
    rms: float


def check_cable_route(output_index: int, threshold: float) -> LoopbackResult:
    """A short frequency sweep identifies the route before recording a reply."""
    rate = 24000
    t = np.arange(rate // 2) / rate
    sweep = np.sin(2 * np.pi * (440 * t + 1400 * t**2)) * np.hanning(t.size)
    pcm = (sweep * 8000).astype("<i2").tobytes()
    return loopback_check(
        pcm, sample_rate=rate, channels=1, cable_input_index=output_index, threshold=threshold
    )


@contextmanager
def temporary_communications_input(device_name: str) -> Iterator[None]:
    """Temporarily route an idle communications role to the existing default cable."""
    pythoncom.CoInitialize()
    try:
        try:
            enumerator = AudioUtilities.GetDeviceEnumerator()

            def endpoint(role: ERole) -> Any:
                return enumerator.GetDefaultAudioEndpoint(EDataFlow.eCapture.value, role.value)

            cable = endpoint(ERole.eMultimedia)
            original = endpoint(ERole.eCommunications)
            if (
                not AudioUtilities.CreateDevice(cable)
                .FriendlyName.casefold()
                .startswith(device_name.casefold())
            ):
                raise AudioDeviceError("voice_default_input_not_cable")
            cable_id, original_id = cable.GetId(), original.GetId()
            if cable_id != original_id:
                sessions = AudioUtilities.CreateDevice(
                    original
                ).AudioSessionManager.GetSessionEnumerator()
                if any(sessions.GetSession(i).GetState() == 1 for i in range(sessions.GetCount())):
                    raise AudioDeviceError("voice_communications_input_busy")
        except AudioDeviceError:
            raise
        except Exception as exc:
            raise AudioDeviceError("voice_communications_input_unavailable") from exc

        try:
            if cable_id != original_id:
                try:
                    AudioUtilities.SetDefaultDevice(cable_id, [ERole.eCommunications])
                    if endpoint(ERole.eCommunications).GetId() != cable_id:
                        raise OSError("capture route did not change")
                except Exception as exc:
                    raise AudioDeviceError("voice_communications_switch_failed") from exc
            yield
        finally:
            if cable_id != original_id:
                try:
                    if endpoint(ERole.eCommunications).GetId() == cable_id:
                        AudioUtilities.SetDefaultDevice(original_id, [ERole.eCommunications])
                        if endpoint(ERole.eCommunications).GetId() != original_id:
                            raise OSError("capture route did not restore")
                except Exception as exc:
                    raise AudioDeviceError("voice_communications_restore_failed") from exc
    finally:
        pythoncom.CoUninitialize()


def cable_capture_active(device_name: str, process_id: int) -> bool:
    """Check the client's capture session on the configured default cable endpoint."""
    pythoncom.CoInitialize()
    try:
        enumerator = AudioUtilities.GetDeviceEnumerator()
        capture = EDataFlow.eCapture.value
        endpoint = enumerator.GetDefaultAudioEndpoint(capture, ERole.eMultimedia.value)
        communications = enumerator.GetDefaultAudioEndpoint(capture, ERole.eCommunications.value)
        device = AudioUtilities.CreateDevice(endpoint)
        # MME truncates the friendly name. Compare the endpoint IDs for the two roles.
        if not device or not device.FriendlyName.casefold().startswith(device_name.casefold()):
            raise AudioDeviceError("voice_default_input_not_cable")
        if communications.GetId() != device.id:
            raise AudioDeviceError("voice_communications_input_differs")
        sessions = device.AudioSessionManager.GetSessionEnumerator()
        for index in range(sessions.GetCount()):
            session = sessions.GetSession(index).QueryInterface(IAudioSessionControl2)
            if session.GetProcessId() == process_id and session.GetState() == 1:
                return True
        return False
    except AudioDeviceError:
        raise
    except Exception as exc:
        raise AudioDeviceError("voice_capture_session_unavailable") from exc
    finally:
        pythoncom.CoUninitialize()


def _matches_playback(pcm: bytes, recorded: bytes, channels: int) -> bool:
    """Normalized cross-correlation allows for latency and changes in cable gain."""
    source = np.frombuffer(pcm, dtype="<i2")
    if source.size % channels or not recorded:
        return False
    reference = source.reshape(-1, channels).mean(axis=1)
    captured = np.frombuffer(recorded, dtype="<i2").astype(np.float64)
    if captured.size < reference.size or reference.size < 2:
        return False
    reference -= reference.mean()
    captured -= captured.mean()
    energy = np.linalg.norm(reference) * np.linalg.norm(captured)
    if energy <= 0:
        return False
    nfft = 1 << (int(reference.size + captured.size) - 1).bit_length()
    cross = np.fft.rfft(captured, nfft) * np.fft.rfft(reference, nfft).conj()
    alignments = np.fft.irfft(cross, nfft)[: captured.size - reference.size + 1]
    return bool(np.max(alignments) / energy >= 0.75)


def loopback_check(
    pcm: bytes,
    *,
    sample_rate: int,
    channels: int,
    cable_input_index: int,
    record_device_index: int = WAVE_MAPPER,
    threshold: float = 0.01,
) -> LoopbackResult:
    """将参考音频播放到 CABLE Input，检查录回信号的音量和波形。

    录音端点默认使用系统默认麦克风。探针也可指定 CABLE Output，
    分别验证系统录音路由和虚拟线缆。微信进程实际使用的端点在打开
    录音面板后单独检查。
    """
    info_rate = sample_rate
    seconds = max(0.5, len(pcm) / (info_rate * channels * 2))
    collected: list[bytes] = []
    errors: list[str] = []

    def _record() -> None:
        try:
            collected.append(
                record_pcm(
                    seconds + 0.8,
                    sample_rate=info_rate,
                    channels=1,
                    device_index=record_device_index,
                    timeout_seconds=seconds + 3.0,
                )
            )
        except AudioDeviceError as exc:
            errors.append(exc.code)

    worker = threading.Thread(target=_record, name="voice-loopback-record", daemon=True)
    worker.start()
    # 给录音线程一点时间真正开始采样，否则开头几百毫秒必然丢掉
    time.sleep(0.25)
    try:
        play_pcm(
            pcm,
            sample_rate=sample_rate,
            channels=channels,
            device_index=cable_input_index,
            timeout_seconds=seconds + 10.0,
        )
    except AudioDeviceError as exc:
        errors.append(exc.code)
    worker.join(timeout=seconds + 10.0)

    if errors:
        return LoopbackResult(ok=False, reason=errors[0], rms=0.0)
    level = rms(collected[0] if collected else b"")
    if level < threshold:
        return LoopbackResult(ok=False, reason="default_mic_silent", rms=level)
    if not _matches_playback(pcm, collected[0] if collected else b"", channels):
        return LoopbackResult(ok=False, reason="signal_mismatch", rms=level)
    return LoopbackResult(ok=True, reason="ok", rms=level)
