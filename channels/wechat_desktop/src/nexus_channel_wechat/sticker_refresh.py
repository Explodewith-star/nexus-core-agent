"""让「刚收藏的表情」不用重启就能发出去。

旧路径只在**启动时**读一次收藏夹：``_load_sticker_catalog`` 建好目录交给发送后端，
之后谁再收藏一张（她自己在会话里右键收藏，或用户手动收藏），那张图对发送路径就是
不存在的——直到下次重启。而"收藏完立刻发出来"正是真人最常见的动作，
所以这里补上一条只读收藏夹、不点界面的增量刷新：

1. 比对 ``kFavEmoticonOrderTable`` 的 md5 集合，没变就什么都不做（**不花一分钱**）；
2. 有新增 → 用现有标签重建目录并交给发送后端（新图即使还没打标，也先能定位）；
3. 新增里没有标签的，后台补标（视觉模型，一张几秒），打完标再重建一次目录，
   平台侧 ``StickerShelfSync`` 按文件 mtime 感知，随后进检索。

**这块只读库、不驱动界面**：UIA 点击（面板开合、格子定位）发生在真正发送那一刻，
刷新在后台线程里跑，不会抢用户焦点。
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from nexus_channel_wechat.sticker_labeling import (
    label_missing_in_background,
    needs_label,
)
from nexus_channel_wechat.stickers import (
    StickerEntry,
    build_entries,
    load_labels,
)

LOGGER = logging.getLogger("nexus.channel.wechat.stickers")

#: 收藏夹轮询间隔。收藏是低频动作，60 秒够快也不会一直开库。
DEFAULT_INTERVAL_SECONDS = 60.0


def missing_labels(favourites: Iterable[str], labels: dict[str, Any]) -> list[str]:
    """收藏里有、但标签**不可用**的那些（V1 的四字字符串也算不可用）。"""
    return [md5 for md5 in sorted(set(favourites)) if needs_label(labels.get(md5))]


def label_missing(
    *,
    catalog_file: str,
    missing: Sequence[str],
    read_frames: Callable[[str], tuple[bytes, ...]],
    on_done: Callable[[], None] | None = None,
) -> threading.Thread | None:
    """后台给缺标签的新表情补标。没有 API Key 时返回 ``None``。"""
    if not missing:
        return None
    api_key = os.environ.get("NEXUS_DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        LOGGER.info("sticker.autolabel_skipped reason=no_api_key")
        return None
    import httpx

    base_url = os.environ.get("NEXUS_DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    model = os.environ.get("NEXUS_LLM_MODEL", "deepseek-flash")
    client = httpx.Client(
        base_url=base_url.rstrip("/"),
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=60.0,
    )

    def post(body: dict[str, Any]) -> dict[str, Any]:
        response = client.post("/chat/completions", json=body)
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    LOGGER.info("sticker.autolabel_start missing=%d", len(missing))
    return label_missing_in_background(
        path=catalog_file,
        missing=missing,
        read_frames=read_frames,
        post=post,
        model=model,
        on_done=on_done,
    )


class StickerCatalogRefresher:
    """按收藏夹变化增量刷新发送目录。

    构造后**不立刻跑**：``_load_sticker_catalog`` 已经建过一次目录，这里只需要
    一个"已知集合"作为基线，避免刚启动就把同一批图重打一遍标签。
    """

    def __init__(
        self,
        *,
        catalog_file: str,
        favorites: Callable[[], Sequence[str]],
        read_frames: Callable[[str], tuple[bytes, ...]],
        publish: Callable[[tuple[StickerEntry, ...]], None],
        autolabel: bool = True,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        known: Iterable[str] = (),
    ) -> None:
        self._catalog_file = catalog_file
        self._favorites = favorites
        self._read_frames = read_frames
        self._publish = publish
        self._autolabel = autolabel
        self._interval = max(5.0, float(interval_seconds))
        self._known = set(known)
        self._labeling = False

    @property
    def known(self) -> set[str]:
        return set(self._known)

    # ------------------------------------------------------------------ 单步

    def refresh(self) -> int:
        """比对一次收藏夹；有变化就重建目录。返回新增条数（0 表示无变化）。"""
        try:
            current = set(self._favorites())
        except Exception as exc:  # 读不到就当没变化，绝不影响文字链路
            LOGGER.info("sticker.refresh_unavailable error_type=%s", type(exc).__name__)
            return 0
        added = current - self._known
        if not added:
            return 0
        labels = load_labels(self._catalog_file)
        self._rebuild(sorted(current), labels)
        self._known = current
        LOGGER.info(
            "sticker.catalog_refreshed added=%d total=%d",
            len(added),
            len(current),
        )
        if self._autolabel:
            self._label_new(added, labels)
        return len(added)

    def run_forever(self, stop: threading.Event) -> None:
        """后台循环。``stop`` 置位后立即醒来退出。"""
        LOGGER.info(
            "sticker.refresh_started interval=%.0fs known=%d", self._interval, len(self._known)
        )
        while not stop.wait(self._interval):
            try:
                self.refresh()
            except Exception:  # 兜底：一条后台线程不能因为一次异常就死掉
                LOGGER.exception("sticker.refresh_failed")
        LOGGER.info("sticker.refresh_stopped")

    # ------------------------------------------------------------------ 内部

    def _rebuild(self, md5s: Sequence[str], labels: dict[str, Any]) -> None:
        try:
            stickers = build_entries(md5s, self._read_frames, labels)
        except Exception as exc:
            LOGGER.warning("sticker.rebuild_failed error_type=%s", type(exc).__name__)
            return
        if stickers:
            self._publish(stickers)

    def _label_new(self, added: set[str], labels: dict[str, Any]) -> None:
        if self._labeling:
            # 上一轮还在打标：这轮只把新图交出去（已能定位），下一轮再补标签。
            LOGGER.info("sticker.autolabel_busy pending=%d", len(added))
            return
        missing = missing_labels(added, labels)
        if not missing:
            return
        thread = None
        try:
            self._labeling = True
            thread = label_missing(
                catalog_file=self._catalog_file,
                missing=missing,
                read_frames=self._read_frames,
                on_done=self._after_label,
            )
        except Exception as exc:
            LOGGER.warning("sticker.autolabel_start_failed error=%s", type(exc).__name__)
        if thread is None:
            self._labeling = False

    def _after_label(self) -> None:
        """打完标重建一次目录：新图的标签此后才会被平台检索到。"""
        try:
            self._rebuild(sorted(self._known), load_labels(self._catalog_file))
        finally:
            self._labeling = False


__all__ = [
    "DEFAULT_INTERVAL_SECONDS",
    "StickerCatalogRefresher",
    "label_missing",
    "missing_labels",
]
