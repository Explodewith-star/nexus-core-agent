"""表情面板定位与匹配。"""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, ImageDraw

from nexus_channel_wechat import sticker_panel as panel
from nexus_channel_wechat.stickers import StickerEntry, build_catalog, favorite_md5s, load_labels


def _png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def checker(color: str) -> bytes:
    """纯色图没有结构（指纹是零范数），测试一律用有纹理的图。"""
    image = Image.new("RGB", (64, 64), "white")
    draw = ImageDraw.Draw(image)
    for x in range(0, 64, 16):
        for y in range(0, 64, 16):
            if (x // 16 + y // 16) % 2 == 0:
                draw.rectangle((x, y, x + 15, y + 15), fill=color)
    return _png(image)


def ring(color: str) -> bytes:
    image = Image.new("RGB", (64, 64), "white")
    ImageDraw.Draw(image).ellipse((8, 8, 56, 56), outline=color, width=8)
    return _png(image)


def stripes(color: str) -> bytes:
    image = Image.new("RGB", (64, 64), "white")
    draw = ImageDraw.Draw(image)
    for offset in range(-64, 64, 12):
        draw.line((offset, 0, offset + 64, 64), fill=color, width=6)
    return _png(image)


def panel_screen(layout: dict[tuple[int, int], bytes]) -> Image.Image:
    """按几何常量拼出一张"面板截图"。"""
    screen = Image.new("RGB", (1320, 960), "white")
    half = panel.CELL_BOX // 2
    for (col, row), data in layout.items():
        with Image.open(io.BytesIO(data)) as image:
            cell = image.convert("RGB").resize((panel.CELL_BOX, panel.CELL_BOX))
        x = panel.GRID_FIRST_CENTER[0] + col * panel.GRID_PITCH
        y = panel.GRID_FIRST_CENTER[1] + row * panel.GRID_PITCH
        screen.paste(cell, (x - half, y - half))
    return screen


def test_fingerprint_of_the_same_picture_is_one() -> None:
    data = checker("black")

    assert panel.similarity(panel.fingerprint(data), panel.fingerprint(data)) > 0.999


def test_fingerprint_ignores_transparent_padding() -> None:
    """透明留白必须被裁掉，否则面板里的缩小版和本地原图对不上。"""
    with Image.open(io.BytesIO(checker("black"))) as source:
        tight = source.convert("RGBA")
    padded = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    padded.paste(tight, (60, 60))

    assert panel.similarity(panel.fingerprint(_png(tight)), panel.fingerprint(_png(padded))) > 0.95


def test_different_pictures_score_lower_than_the_threshold() -> None:
    left = panel.fingerprint(checker("black"))
    right = panel.fingerprint(ring("red"))

    assert left is not None and right is not None
    assert panel.similarity(left, right) < panel.MATCH_THRESHOLD


def test_panel_geometry_scales_with_window_height() -> None:
    """面板贴底展开：窗口变高时底部元素跟着下移。

    2026-11-10 真机窗口是 1320×1154，而常量是按 960 高量的——
    写死的 ``SMILEY_BUTTON=(483, 911)`` 落在了输入框上方，点了也打不开面板，
    日志表现为 ``sticker.panel_not_confident``（整屏匹配全部认不准）。
    """
    # 基准高度下原样返回。
    assert panel.panel_point(panel.SMILEY_BUTTON, 960) == panel.SMILEY_BUTTON
    # 高 194px 就整体下移 194px（距底距离不变）。
    assert panel.panel_point(panel.SMILEY_BUTTON, 1154) == (483, 1105)
    assert panel.panel_point(panel.FAVORITES_TAB, 1154) == (334, 1038)
    # 第一格同样要跟着下移，不能留在 265——否则截到的是聊天区而不是面板。
    first = next(item for item in panel.cell_centers(height=1154) if item[:2] == (0, 0))
    assert first[3] == 459


def test_favorites_grid_is_twice_the_native_grid() -> None:
    """❤收藏 tab 的格子是「所有表情」tab 的 2 倍大。

    原生表情是 10 列 × 66，收藏是 5 列 × 132（1320 宽的窗口里两者都刚好铺满）。
    2026-11-10 之前这里用的是原生表情的几何，于是收藏面板每格都裁到了
    半个表情加隔壁留白，8 个收藏全部认不准。
    """
    assert panel.GRID_COLUMNS == 5
    assert panel.GRID_PITCH == 132
    assert panel.CELL_BOX < panel.GRID_PITCH, "格子不能宽到碰隔壁"
    _col, _row, left, _top = next(
        item for item in panel.cell_centers(height=960) if item[:2] == (0, 0)
    )
    _col, _row, right, _top = next(
        item for item in panel.cell_centers(height=960) if item[:2] == (4, 0)
    )
    assert right - left == 4 * panel.GRID_PITCH
    # 右边不能出界（窗口宽 1320）。
    assert right + panel.CELL_BOX // 2 <= 1320


def test_choose_cell_finds_each_sticker_in_its_own_cell() -> None:
    shapes = {"a" * 32: checker("black"), "b" * 32: ring("red"), "c" * 32: stripes("blue")}
    screen = panel_screen(
        {(0, 0): shapes["a" * 32], (2, 1): shapes["b" * 32], (4, 2): shapes["c" * 32]}
    )
    catalog = [(md5, panel.fingerprint(data)) for md5, data in shapes.items()]

    got_a = panel.choose_cell(screen, catalog, "a" * 32)
    got_b = panel.choose_cell(screen, catalog, "b" * 32)
    got_c = panel.choose_cell(screen, catalog, "c" * 32)

    assert got_a is not None and (got_a.col, got_a.row) == (0, 0)
    assert got_b is not None and (got_b.col, got_b.row) == (2, 1)
    assert got_c is not None and (got_c.col, got_c.row) == (4, 2)
    assert got_a.score > panel.MATCH_THRESHOLD


def test_choose_cell_refuses_when_the_sticker_is_not_on_the_panel() -> None:
    """面板上没有这张表情时必须返回 None —— 认不准就不发是唯一的正确行为。"""
    known = {"a" * 32: checker("black"), "b" * 32: ring("red")}
    screen = panel_screen({(0, 0): known["a" * 32]})
    catalog = [(md5, panel.fingerprint(data)) for md5, data in known.items()]

    assert panel.choose_cell(screen, catalog, "b" * 32) is None


def test_choose_cell_refuses_an_unknown_sticker() -> None:
    screen = panel_screen({(0, 0): checker("black")})

    assert panel.choose_cell(screen, [], "f" * 32) is None


def fake_db(rows: list[tuple[str]]) -> object:
    class _Conn:
        def execute(self, sql: str) -> list[tuple[str]]:
            assert "kFavEmoticonOrderTable" in sql
            return rows

        def close(self) -> None:
            raise RuntimeError("close 失败不该影响目录")

    class _Db:
        _db_files: tuple[tuple[str, str, None], ...] = (
            ("rel", r"C:\synthetic\db_storage\emoticon\emoticon.db", None),
        )

        def _open(self, rel: str) -> _Conn:
            return _Conn()

    return _Db()


def test_favorite_md5s_skips_the_builtin_toys() -> None:
    db = fake_db([("dice_emoticon_md5",), ("jsb_emoticon_md5",), ("a" * 32,), ("",)])

    assert favorite_md5s(db) == ("a" * 32,)


def test_favorite_md5s_degrades_when_the_db_is_missing() -> None:
    assert favorite_md5s(object()) == ()


def test_build_catalog_skips_unreadable_stickers() -> None:
    db = fake_db([("a" * 32,), ("b" * 32,)])

    def read(md5: str) -> tuple[bytes, ...] | None:
        if md5 == "a" * 32:
            return (checker("black"),)
        raise RuntimeError("读不到")

    catalog = build_catalog(db, read, {"a" * 32: "黑的"})

    assert [entry.md5 for entry in catalog] == ["a" * 32]
    assert catalog[0].label == "黑的"
    assert catalog[0].key == "a" * 8


def test_load_labels_handles_missing_and_broken_files(tmp_path: Path) -> None:
    assert load_labels("") == {}
    assert load_labels(str(tmp_path / "missing.json")) == {}
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert load_labels(str(broken)) == {}
    good = tmp_path / "good.json"
    good.write_text('{"' + "a" * 32 + '": "看戏", "x": ""}', encoding="utf-8")
    assert load_labels(str(good)) == {"a" * 32: "看戏"}


def test_sticker_entry_key_is_md5_prefix() -> None:
    entry = StickerEntry(md5="0123456789abcdef" * 2, label="", fingerprint=(1.0,))

    assert entry.key == "01234567"
