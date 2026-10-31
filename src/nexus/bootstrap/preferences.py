"""种子偏好的加载。

**为什么在 bootstrap 而不在 domain**：读文件是 IO，领域层必须保持纯函数
（可重放、可测）。这与 persona 的加载（``bootstrap/persona.py``）是同一个判断。

**文件缺失时的方向是"她什么都不在乎"，不是"报错崩掉"**：偏好是增强项，
没有它回复照样工作，只是她会变得没有主见。但**必须打 ERROR**——
静默回退会让"她怎么又变得没脾气了"极难排查。
"""

from __future__ import annotations

import json
from pathlib import Path

import structlog

from nexus.modules.conversation.domain.preference import (
    Preference,
    PreferenceKind,
    PreferenceState,
)

LOGGER = structlog.get_logger(__name__)

DEFAULT_PATH = "config/preferences/ds_whale.json"
REPO_ROOT = Path(__file__).resolve().parents[3]


def resolve_path(raw: str) -> Path:
    """相对路径先按当前目录找，再按仓库根找。与 persona 的解析保持一致。"""
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate
    if candidate.exists():
        return candidate
    return REPO_ROOT / candidate


def load_preferences(raw: str) -> tuple[Preference, ...]:
    """从 JSON 读种子偏好。任何问题都降级为"没有偏好"并打日志。"""
    path = resolve_path(raw)
    if not path.is_file():
        LOGGER.error(
            "preferences.file_missing",
            path=str(path),
            consequence="她将没有任何自己的喜恶，回复会显得没有主见",
        )
        return ()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        LOGGER.error("preferences.unreadable", path=str(path), error=str(exc))
        return ()

    collected: list[Preference] = []
    for kind, key in ((PreferenceKind.LIKE, "likes"), (PreferenceKind.DISLIKE, "dislikes")):
        for entry in payload.get(key) or []:
            try:
                collected.append(
                    Preference(
                        pref_id=str(entry["id"]),
                        kind=kind,
                        strength=float(entry["strength"]),
                        topics=tuple(str(item) for item in (entry.get("topics") or ())),
                        patterns=tuple(str(pattern) for pattern in entry.get("patterns") or ()),
                        statement=str(entry["statement"]).strip(),
                        behaviour=str(entry.get("behaviour") or "").strip(),
                        boundary=str(entry.get("boundary") or "").strip(),
                        state=PreferenceState.LIKE,
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                # 单条写坏不该让整份偏好失效——其余条目仍然有用。
                LOGGER.warning("preferences.entry_invalid", entry=entry, error=str(exc))

    LOGGER.info(
        "preferences.loaded",
        path=str(path),
        likes=sum(1 for item in collected if item.kind is PreferenceKind.LIKE),
        dislikes=sum(1 for item in collected if item.kind is PreferenceKind.DISLIKE),
    )
    return tuple(collected)
