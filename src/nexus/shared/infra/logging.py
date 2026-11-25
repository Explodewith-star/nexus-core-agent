"""结构化日志。

统一出口，禁止使用 print。生产环境输出 JSON 便于采集，本地可切换为
ConsoleRenderer。

**必须同时落盘**（2026-11-24 加）：平台原先只打控制台窗口，`cmd /k` 一关
就什么都没有。那天 9 条 `llm_unavailable` 被永久丢弃，事后想查是什么 HTTP
状态码、什么响应体，库里只有四个字母——排查只能靠推断。通道有这个待遇
（``wechatauto_logs/app_*.log``），平台反而没有，这是不对称的。
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import re
import sys
from pathlib import Path
from typing import Any

import structlog

#: ANSI 转义（颜色）。文件里一律剥掉，见 ``_PlainFormatter``。
_ANSI = re.compile(r"\x1b\[[0-9;]*m")

#: 日志目录与保留天数。按天切分、留 7 天：够回溯一个"隔几天才复现"的问题，
#: 又不至于把磁盘占满（一天约 10~30MB）。
LOG_DIR = Path("logs")
LOG_KEEP_DAYS = 7


def _under_test() -> bool:
    """当前进程是不是测试进程。

    测试会真的走 ``create_app``（用 TestClient），所以文件 handler 会在测试里
    也建起来——那等于把 `tenant=t1 / conversation_id=c1` 这类假数据混进生产
    日志。实测一次 gate 就往 ``logs/platform.log`` 里写了几十行 testserver
    请求，真正要查的那天记录被冲散。**测试进程一律不落盘。**
    """
    return "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def configure_logging(
    level: str = "INFO",
    json_output: bool = True,
    *,
    log_dir: Path | None = None,
) -> None:
    """配置标准库 logging 与 structlog。可重复调用（幂等）。

    ``log_dir`` 为 ``None`` 时用 ``logs/``；目录建不出来就只打控制台——
    **日志落盘失败绝不能影响启动**。
    """
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if not _under_test():
        with_file = _file_handler(log_dir or LOG_DIR)
        if with_file is not None:
            handlers.append(with_file)

    logging.basicConfig(
        format="%(message)s",
        level=level.upper(),
        handlers=handlers,
        force=True,
    )

    shared_processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]
    renderer: Any = (
        structlog.processors.JSONRenderer() if json_output else structlog.dev.ConsoleRenderer()
    )

    structlog.configure(
        processors=[*shared_processors, renderer],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def _file_handler(log_dir: Path) -> logging.Handler | None:
    """按天切分的文件 handler；任何失败都返回 ``None``（只打控制台）。"""
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.TimedRotatingFileHandler(
            filename=str(log_dir / "platform.log"),
            when="midnight",
            backupCount=LOG_KEEP_DAYS,
            encoding="utf-8",
        )
        # 一行一个 JSON 对象（json 模式）或一行一条 ConsoleRenderer 文本，
        # **并且剥掉 ANSI**：ConsoleRenderer 会无条件上色，而文件里的
        # ``\x1b[2m2026-11-25T…`` 会让 grep / jq / 任何按行首解析的工具失效
        # （2026-11-25 实测 24949 行全部带转义）。控制台那份仍然有颜色。
        handler.setFormatter(_PlainFormatter("%(message)s"))
        return handler
    except OSError as exc:  # pragma: no cover - 磁盘/权限问题
        print(f"[logging] 无法写入日志文件（{exc}），仅输出到控制台", file=sys.stderr)
        return None


class _PlainFormatter(logging.Formatter):
    """去掉 ANSI 转义的文件格式化器。"""

    def format(self, record: logging.LogRecord) -> str:
        return _ANSI.sub("", super().format(record))


def get_logger(name: str) -> Any:
    """取得带名字的 logger。"""
    return structlog.get_logger(name)
