"""日志落盘的边界：测试进程不许往生产日志里写。"""

from __future__ import annotations

import logging
import logging.handlers
from pathlib import Path

from nexus.shared.infra import logging as app_logging


def test_test_process_does_not_create_log_file(tmp_path: Path) -> None:
    """跑测试时 ``create_app`` 也会被调用；文件 handler 必须自己让路。"""
    app_logging.configure_logging("INFO", True, log_dir=tmp_path)

    assert not (tmp_path / "platform.log").exists()
    file_handlers = [
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, logging.FileHandler)
    ]
    assert file_handlers == []


def test_file_handler_appends_one_line_per_record(tmp_path: Path) -> None:
    """绕过守卫直接建 handler：按天切分 + 一行一条，便于 grep。"""
    handler = app_logging._file_handler(tmp_path)
    assert handler is not None
    try:
        assert isinstance(handler, logging.handlers.TimedRotatingFileHandler)
        record = logging.LogRecord("t", logging.INFO, __file__, 1, "hello", None, None)
        handler.emit(record)
        handler.flush()
        assert (tmp_path / "platform.log").read_text(encoding="utf-8") == "hello\n"
    finally:
        handler.close()


def test_file_handler_strips_ansi_escapes(tmp_path: Path) -> None:
    """文件里不许留 ANSI：带了转义就没法 grep / jq / 按行首解析时间。

    2026-11-25 实测：ConsoleRenderer 会无条件上色，一天 24949 行**全部**
    带 ``\\x1b[2m`` 前缀，体积 16MB 而有用的记录混在里面翻不出来。
    """
    handler = app_logging._file_handler(tmp_path)
    assert handler is not None
    try:
        record = logging.LogRecord(
            "t",
            logging.INFO,
            __file__,
            1,
            "\x1b[2m2026-11-25T01:00:00Z\x1b[0m [\x1b[32minfo\x1b[0m] 事件",
            None,
            None,
        )
        handler.emit(record)
        handler.flush()
        text = (tmp_path / "platform.log").read_text(encoding="utf-8")
        assert "\x1b[" not in text
        assert text.startswith("2026-11-25T01:00:00Z [info] 事件")
    finally:
        handler.close()
