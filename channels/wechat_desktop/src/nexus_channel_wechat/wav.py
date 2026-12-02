"""WAV 解析与校验：只回答「这段音频能不能当一条微信语音发出去」。

三个必须处理的现实（都是实测出来的，不是防患于未然）：

1. **硅基流动 TTS 返回的是流式 WAV**。``data`` 块长度写成
   ``0x7FFFFFC0`` 这类占位值——实测一个 98,094 字节的文件里写着 21 亿帧，
   按头部算时长会得到「24 小时」。按**实际字节数**算才是 2 秒。
2. 微信语音上限 60 秒；我们自己在配置里收得更紧（``voice_max_seconds``），
   因为 20 秒以上的语音读起来像播报，而不像人在群里随口说一句。
3. 只接受 PCM（``wFormatTag=1``）。ADPCM / 浮点 WAV 能播但设备组合千差万别，
   宁可在这里判失败（上层退回文字），也不要在录音中途出问题。
"""

from __future__ import annotations

import io
import struct
import wave
from dataclasses import dataclass

#: 头部时长字段不可信时的占位值。0x7FFFFFC0 是流式编码器的常见写法，
#: 0xFFFFFFFF 是「边写边算」的另一种写法。
_PLACEHOLDER_SIZES = frozenset({0xFFFFFFFF, 0x7FFFFFC0, 0x7FFFFFFF})

#: 微信能录到的采样率范围。超出就说明这段音频不是给人听的。
_MIN_RATE = 8000
_MAX_RATE = 48000


class WavError(Exception):
    """``code`` 是闭集机器码，可直接进审计与日志。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, kw_only=True)
class WavInfo:
    channels: int
    sample_rate: int
    bits: int
    data: bytes

    @property
    def frame_bytes(self) -> int:
        return max(1, self.channels * self.bits // 8)

    @property
    def seconds(self) -> float:
        return len(self.data) / (self.sample_rate * self.frame_bytes)

    def to_wav(self) -> bytes:
        """写入实际帧数，使浏览器和参考音接口能正确读取流式 PCM。"""
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as out:
            out.setparams((self.channels, self.bits // 8, self.sample_rate, 0, "NONE", "NONE"))
            out.writeframes(self.data)
        return buffer.getvalue()


def parse_wav(payload: bytes) -> WavInfo:
    """严格解析 PCM WAV。任何不合规都抛 :class:`WavError`，不做猜测。"""
    if len(payload) < 44 or payload[:4] != b"RIFF" or payload[8:12] != b"WAVE":
        raise WavError("wav_header_invalid")

    offset = 12
    fmt: tuple[int, int, int, int] | None = None
    data: bytes | None = None
    while offset + 8 <= len(payload):
        chunk_id = payload[offset : offset + 4]
        (declared,) = struct.unpack("<I", payload[offset + 4 : offset + 8])
        body_start = offset + 8
        available = len(payload) - body_start
        # 占位值（流式 WAV）按「到文件尾」算；正常值按声明值算，但不越过文件尾。
        size = available if declared in _PLACEHOLDER_SIZES else min(declared, available)
        body = payload[body_start : body_start + size]

        if chunk_id == b"fmt ":
            if len(body) < 16:
                raise WavError("wav_fmt_invalid")
            tag, channels, rate, _byte_rate, block_align, bits = struct.unpack("<HHIIHH", body[:16])
            if tag != 1:
                raise WavError("wav_not_pcm")
            if channels not in (1, 2):
                raise WavError("wav_channels_unsupported")
            if bits != 16:
                raise WavError("wav_bits_unsupported")
            if not _MIN_RATE <= rate <= _MAX_RATE:
                raise WavError("wav_rate_unsupported")
            if block_align not in (channels * 2, 0):
                raise WavError("wav_block_align_invalid")
            fmt = (channels, rate, bits, block_align)
        elif chunk_id == b"data":
            data = body
            # ``data`` 是最后一个块；占位长度时后面不会再有真数据。
            if declared in _PLACEHOLDER_SIZES:
                break
        # 奇数长度块要按 word 对齐，否则后面所有块都错位
        offset = body_start + size + (size & 1)

    if fmt is None:
        raise WavError("wav_fmt_missing")
    if data is None or not data:
        raise WavError("wav_data_missing")
    channels, rate, bits, _ = fmt
    return WavInfo(channels=channels, sample_rate=rate, bits=bits, data=data)


def check_speakable(info: WavInfo, *, min_seconds: float, max_seconds: float) -> None:
    """时长闸门。太短是「咳一声」，太长是播报。"""
    seconds = info.seconds
    if seconds <= 0:
        raise WavError("wav_empty")
    if seconds < min_seconds:
        raise WavError("wav_too_short")
    if seconds > max_seconds:
        raise WavError("wav_too_long")
