"""收藏表情目录：面板顺序 + 本地素材 + 语义标签。

机器人发表情最容易翻车的不是"选得对不对"，是**点错格**：表情面板不在 UIA 树里
（实测 140 个节点里一个格子都没有），只能靠截图 + 坐标，点错一格就发出去了。
所以必须有"目录"：知道面板上有哪些表情、它们长什么样，才能在点击前做匹配校验。

指纹与匹配算法在 :mod:`nexus_channel_wechat.sticker_panel`（同一份实现，
目录与校验共用，避免两边算法漂移）。
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nexus_channel_wechat.sticker_panel import fingerprint

LOGGER = logging.getLogger("nexus.channel.wechat.stickers")

#: 内置玩具（骰子/猜拳）在顺序表里是伪 md5，没有本地素材，不能当普通表情发。
_BUILTIN_MD5S = frozenset({"dice_emoticon_md5", "jsb_emoticon_md5"})


@dataclass(frozen=True, kw_only=True)
class StickerEntry:
    """一个可以发的收藏表情。"""

    md5: str
    label: str
    fingerprint: tuple[float, ...]

    @property
    def key(self) -> str:
        """给模型看的短 id：md5 前 8 位。

        完整 md5 有 32 位，写进 Prompt 只是噪音；前 8 位在同一份目录里不会撞，
        而通道侧仍按完整 md5 发。
        """
        return self.md5[:8]


def favorite_md5s(db: Any) -> tuple[str, ...]:
    """从 `emoticon.db` 的 `kFavEmoticonOrderTable` 取面板顺序。

    vendor 没有公开接口，只能用它的私有打开方式（``_db_files`` / ``_open``）：
    这条库是加密的，直接 sqlite3 打不开。取不到就返回空——**发表情是增强项，
    没有目录就不发，绝不影响文字链路。**
    """
    try:
        rel = next(
            rel for rel, path, _ in db._db_files if str(path).lower().endswith("emoticon.db")
        )
        conn = db._open(rel)
    except Exception as exc:
        LOGGER.info("sticker.catalog_unavailable error_type=%s", type(exc).__name__)
        return ()
    try:
        rows = [
            str(row[0] or "").strip()
            for row in conn.execute("SELECT md5 FROM kFavEmoticonOrderTable")
        ]
    except Exception as exc:
        LOGGER.info("sticker.catalog_query_failed error_type=%s", type(exc).__name__)
        return ()
    finally:
        with contextlib.suppress(Exception):
            conn.close()
    return tuple(item for item in rows if item and item not in _BUILTIN_MD5S)


def build_catalog(
    db: Any,
    read: Callable[[str], tuple[bytes, ...] | None],
    labels: dict[str, str],
) -> tuple[StickerEntry, ...]:
    """顺序表 + 本地素材 + 标签 ＝ 可发目录。

    素材读不到、或算不出指纹的表情直接跳过：没有指纹就没法在面板上定位它，
    留着只会点错格。
    """
    entries: list[StickerEntry] = []
    for md5 in favorite_md5s(db):
        try:
            frames = read(md5)
        except Exception as exc:
            LOGGER.info("sticker.unreadable md5=%s error_type=%s", md5[:8], type(exc).__name__)
            continue
        if not frames:
            continue
        mark = fingerprint(frames[0])
        if mark is None:
            continue
        entries.append(StickerEntry(md5=md5, label=labels.get(md5, ""), fingerprint=mark))
    LOGGER.info(
        "sticker.catalog entries=%d labelled=%d",
        len(entries),
        sum(1 for entry in entries if entry.label),
    )
    return tuple(entries)


def load_labels(path: str) -> dict[str, str]:
    """读语义标签缓存（md5 -> 两到八个字的描述）。文件不存在就是空字典。"""
    if not path:
        return {}
    file = Path(path)
    if not file.is_file():
        return {}
    try:
        payload = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        LOGGER.warning("sticker.labels_invalid error_type=%s", type(exc).__name__)
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        str(key): str(value).strip()
        for key, value in payload.items()
        if isinstance(key, str) and isinstance(value, str) and value.strip()
    }
