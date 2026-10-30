"""import-linter 的跨平台包装。

原因：Windows 上 Python 的 stdout 在被重定向（pre-commit / CI）时使用系统编码
（中文 Windows 为 cp936），import-linter 输出的部分字符无法编码，导致
``UnicodeEncodeError`` 并以非 0 退出——看起来像"契约被破坏"。

本包装在调用前把输出流强制为 UTF-8，行为与直接运行 ``lint-imports`` 一致。

用法::

    uv run python scripts/lint_imports.py
"""

from __future__ import annotations

import sys


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")

    from importlinter.cli import lint_imports_command

    return int(lint_imports_command() or 0)


if __name__ == "__main__":
    raise SystemExit(main())
