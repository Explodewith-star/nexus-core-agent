"""SILK v3 -> WAV（微信语音的唯一可用解码路径）。

为什么是 Node 子进程而不是纯 Python：

* ffmpeg **不支持 SILK**，`imageio_ffmpeg` 帮不上忙；
* Python 侧唯一成熟的 `pilk` 是 **GPL-3.0**（本项目 Apache-2.0）且需要 MSVC
  编译，两条都不可接受；
* `silk-wasm` 是 **MIT**、纯 wasm、无需编译，但只提供 JS 绑定。

所以把 `silk-wasm` 的运行时（`silk-wasm.cjs` + `silk.wasm`，MIT）随包内置，
用 15 行 `decode.cjs` 起一个最小子进程。代价是部署需要 Node（与已经依赖
ffmpeg 外部二进制是同一类前提），换来的是许可证干净、无需编译器。
"""

from __future__ import annotations

import io
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

SILK_NODE_MISSING = "silk_node_missing"
SILK_DECODE_FAILED = "silk_decode_failed"
SILK_INPUT_INVALID = "silk_input_invalid"

#: 微信语音是单声道 16-bit；`silk-wasm` 支持 8000~48000，24000 与微信一致。
SAMPLE_RATE = 24000
#: 一条语音的上限。微信语音最长 60 秒，SILK 压缩后一般 < 100KB，留足余量。
MAX_SILK_BYTES = 2 * 1024 * 1024

_SILK_MAGIC = b"#!SILK_V3"
_DECODER = Path(__file__).resolve().parent / "silk_codec" / "decode.cjs"


class SilkDecodeError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def node_executable(node: str | None = None) -> str | None:
    """可用就返回路径，否则 None。启动自检与解码共用同一个判断。"""
    if node:
        return node if Path(node).is_file() else None
    return shutil.which("node")


def silk_to_wav(
    silk: bytes,
    *,
    node: str | None = None,
    timeout: float = 20.0,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    """SILK 字节 -> 单声道 16-bit WAV。

    失败一律抛 :class:`SilkDecodeError`（机器码），调用方据此决定"退回
    ``[语音]`` 占位"还是"重试"——语音转写失败不该影响这条消息的其它内容。
    """
    if not silk or len(silk) > MAX_SILK_BYTES:
        raise SilkDecodeError(SILK_INPUT_INVALID)
    # 微信的 silk 头是 ``\\x02#!SILK_V3``，只在开头几字节里找，别做全文扫描。
    if _SILK_MAGIC not in silk[:16]:
        raise SilkDecodeError(SILK_INPUT_INVALID)
    executable = node_executable(node)
    if executable is None:
        raise SilkDecodeError(SILK_NODE_MISSING)
    if not _DECODER.is_file():
        raise SilkDecodeError(SILK_NODE_MISSING)

    with tempfile.TemporaryDirectory(prefix="nexus-silk-") as workdir:
        source = Path(workdir) / "input.silk"
        target = Path(workdir) / "output.pcm"
        source.write_bytes(silk)
        try:
            completed = subprocess.run(  # noqa: S603 - fixed script, no user input in argv
                [executable, str(_DECODER), str(source), str(target), str(sample_rate)],
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise SilkDecodeError(SILK_DECODE_FAILED) from None
        except OSError:
            raise SilkDecodeError(SILK_NODE_MISSING) from None
        if completed.returncode != 0 or not target.is_file():
            raise SilkDecodeError(SILK_DECODE_FAILED)
        pcm = target.read_bytes()
    if not pcm or len(pcm) % 2:
        raise SilkDecodeError(SILK_DECODE_FAILED)
    return _wav(pcm, sample_rate)


def _wav(pcm: bytes, sample_rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(pcm)
    return buffer.getvalue()


def check_node(node: str | None = None) -> None:
    """启动自检：Node 不可用就让通道日志说清楚，而不是等到第一条语音才失败。"""
    executable = node_executable(node)
    if executable is None:
        raise SilkDecodeError(SILK_NODE_MISSING)
    try:
        completed = subprocess.run(  # noqa: S603
            [executable, "--version"], capture_output=True, timeout=5.0, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        raise SilkDecodeError(SILK_NODE_MISSING) from None
    if completed.returncode != 0 or not completed.stdout.startswith(b"v"):
        raise SilkDecodeError(SILK_NODE_MISSING)
    if sys.platform == "win32" and not _DECODER.is_file():  # pragma: no cover
        raise SilkDecodeError(SILK_NODE_MISSING)
