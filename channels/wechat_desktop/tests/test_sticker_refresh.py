"""收藏夹增量刷新：她刚收藏的表情要能在**不重启**的情况下进入可发目录。

这批用例守的是三件容易悄悄失效的事：
1. 收藏没变时**不能**反复重建目录（每 60 秒开库 + 重算指纹本身就是开销，
   更别说打标要花钱）；
2. 有新增时**必须**把新图交给发送后端——否则用户看到的是"收藏了但发不出来"；
3. 打标这一环失败（没 Key、模型报错）不能让整个刷新挂掉，
   新图哪怕还没标签也要先能被定位到。
"""

from __future__ import annotations

import io
import threading
from typing import Any

from PIL import Image, ImageDraw

from nexus_channel_wechat import sticker_refresh
from nexus_channel_wechat.stickers import StickerEntry


def _png(color: str) -> bytes:
    """带纹理的小图。**纯色不行**：指纹是零均值单位范数，纯色算出来是 None（等于读不到）。"""
    image = Image.new("RGB", (32, 32), "black")
    draw = ImageDraw.Draw(image)
    for index in range(0, 32, 8):
        draw.rectangle([index, index, index + 7, index + 7], fill=color)
        draw.rectangle([index + 12, 4, index + 19, 11], fill=color)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _refresher(
    files: dict[str, str],
    published: list[tuple[StickerEntry, ...]],
    *,
    favs: list[str] | None = None,
    autolabel: bool = False,
) -> sticker_refresh.StickerCatalogRefresher:
    state = {"favs": list(favs or [])}

    def favorites() -> list[str]:
        return list(state["favs"])

    def read(md5: str) -> tuple[bytes, ...]:
        return (_png(files[md5]),)

    refresher = sticker_refresh.StickerCatalogRefresher(
        catalog_file="",
        favorites=favorites,
        read_frames=read,
        publish=published.append,
        autolabel=autolabel,
        known=state["favs"],
    )
    refresher._test_state = state  # type: ignore[attr-defined]
    return refresher


def test_refresh_without_new_favorites_does_nothing() -> None:
    published: list[tuple[StickerEntry, ...]] = []
    refresher = _refresher({"a" * 32: "red"}, published, favs=["a" * 32])

    assert refresher.refresh() == 0
    assert published == []


def test_refresh_publishes_a_catalog_that_contains_the_new_sticker() -> None:
    published: list[tuple[StickerEntry, ...]] = []
    refresher = _refresher({"a" * 32: "red", "b" * 32: "blue"}, published, favs=["a" * 32])
    refresher._test_state["favs"] = ["a" * 32, "b" * 32]  # type: ignore[attr-defined]

    assert refresher.refresh() == 1
    assert [entry.md5 for entry in published[-1]] == ["a" * 32, "b" * 32]
    assert refresher.known == {"a" * 32, "b" * 32}
    # 第二轮没有变化，不该再重建
    assert refresher.refresh() == 0
    assert len(published) == 1


def test_refresh_survives_a_failing_reader() -> None:
    """素材读不到时 build_entries 会跳过它——刷新不能因此抛异常。"""
    published: list[tuple[StickerEntry, ...]] = []
    refresher = sticker_refresh.StickerCatalogRefresher(
        catalog_file="",
        favorites=lambda: ["a" * 32, "b" * 32],
        read_frames=lambda md5: (
            (_png("red"),) if md5 == "a" * 32 else (_ for _ in ()).throw(RuntimeError("读不到"))
        ),
        publish=published.append,
        autolabel=False,
        known=[],
    )

    assert refresher.refresh() == 2
    assert [entry.md5 for entry in published[-1]] == ["a" * 32]


def test_refresh_degrades_when_the_favorites_cannot_be_read() -> None:
    published: list[tuple[StickerEntry, ...]] = []
    refresher = sticker_refresh.StickerCatalogRefresher(
        catalog_file="",
        favorites=lambda: (_ for _ in ()).throw(RuntimeError("db 挂了")),
        read_frames=lambda md5: (_png("red"),),
        publish=published.append,
        autolabel=False,
        known=[],
    )

    assert refresher.refresh() == 0
    assert published == []


def test_missing_labels_treats_v1_strings_as_unlabelled() -> None:
    """V1 的四字字符串进不了检索，必须算"没打标"。"""
    labels: dict[str, Any] = {"a" * 32: "无语", "b" * 32: {"substitutes": ["无语"]}}

    assert sticker_refresh.missing_labels(["a" * 32, "b" * 32, "c" * 32], labels) == [
        "a" * 32,
        "c" * 32,
    ]


def test_autolabel_without_api_key_does_not_start_a_thread(monkeypatch: Any) -> None:
    monkeypatch.delenv("NEXUS_DEEPSEEK_API_KEY", raising=False)

    assert (
        sticker_refresh.label_missing(catalog_file="", missing=["a" * 32], read_frames=lambda m: ())
        is None
    )


def test_refresh_marks_itself_busy_while_labeling(monkeypatch: Any) -> None:
    """上一轮打标还没完时，新一轮只交目录、不重复起线程（否则会在钱上翻倍）。"""
    started: list[tuple[str, ...]] = []

    def fake_label_missing(**kwargs: Any) -> threading.Thread:
        started.append(tuple(kwargs["missing"]))
        return threading.Thread(target=lambda: None)

    monkeypatch.setattr(sticker_refresh, "label_missing", fake_label_missing)
    published: list[tuple[StickerEntry, ...]] = []
    refresher = _refresher({"a" * 32: "red", "b" * 32: "blue"}, published, autolabel=True)
    refresher._test_state["favs"] = ["a" * 32]  # type: ignore[attr-defined]

    assert refresher.refresh() == 1
    refresher._test_state["favs"] = ["a" * 32, "b" * 32]  # type: ignore[attr-defined]
    assert refresher.refresh() == 1

    assert started == [("a" * 32,)]
    assert refresher._labeling is True
    refresher._after_label()
    assert refresher._labeling is False
