"""人设文件加载。

**为什么人设要放在文件里而不是代码里**：它会被反复改（措辞、语气词配额、
边界），改人设不该改 Python、不该重跑 mypy、更不该让一次缩进错误把服务弄挂。
放在可 diff 的 markdown 里，改完重启即生效，回滚就是 ``git checkout``。

**为什么不放 ``.env``**：多行中文在 PowerShell 上已经踩过两次（GBK 毁文件、
``Set-Content`` 加 BOM）。人设还要能看 diff、能评审，环境变量两样都做不到。

**为什么缺失不阻断启动**：人设是内容，缺了聊天还能用；但必须打 ERROR——
静默回退到内置默认人设的症状是"改了文件却没生效"，排查方向会完全错。
"""

from __future__ import annotations

from pathlib import Path

import structlog

from nexus.modules.conversation.application.prompt import DEFAULT_PERSONA

LOGGER = structlog.get_logger(__name__)

#: ``src/nexus/bootstrap/persona.py`` 上溯三级 = 仓库根。
_REPO_ROOT_DEPTH = 3


def resolve_persona_path(raw: str) -> Path:
    """绝对路径直用；相对路径依次试 cwd 与仓库根。

    **为什么要试仓库根**：服务可能在任意目录下被拉起（``uv run uvicorn`` 的
    cwd 通常就是仓库根，但部署到服务器后不一定）。只认 cwd 会让"本地好好的、
    换个目录启动就退回默认人设"，而症状只体现在回复风格上，极难查。
    """
    path = Path(raw)
    if path.is_absolute():
        return path
    root = Path(__file__).resolve().parents[_REPO_ROOT_DEPTH]
    for candidate in (Path.cwd() / path, root / path):
        if candidate.is_file():
            return candidate
    return Path.cwd() / path


def load_persona(raw: str) -> str:
    """读人设文件。读不到就退回内置默认人设，并且**必须是 ERROR 级**。"""
    if not raw.strip():
        LOGGER.error("persona.not_configured", fallback="builtin_default")
        return DEFAULT_PERSONA
    path = resolve_persona_path(raw)
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        LOGGER.error(
            "persona.unreadable", path=str(path), error=str(exc), fallback="builtin_default"
        )
        return DEFAULT_PERSONA
    if not text:
        LOGGER.error("persona.empty", path=str(path), fallback="builtin_default")
        return DEFAULT_PERSONA
    LOGGER.info("persona.loaded", path=str(path), chars=len(text))
    return text
