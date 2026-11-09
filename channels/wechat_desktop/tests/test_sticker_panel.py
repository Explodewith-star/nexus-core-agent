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


def test_choose_cell_finds_each_sticker_in_its_own_cell() -> None:
    shapes = {"a" * 32: checker("black"), "b" * 32: ring("red"), "c" * 32: stripes("blue")}
    screen = panel_screen(
        {(0, 0): shapes["a" * 32], (2, 1): shapes["b" * 32], (4, 3): shapes["c" * 32]}
    )
    catalog = [(md5, panel.fingerprint(data)) for md5, data in shapes.items()]

    got_a = panel.choose_cell(screen, catalog, "a" * 32)
    got_b = panel.choose_cell(screen, catalog, "b" * 32)
    got_c = panel.choose_cell(screen, catalog, "c" * 32)

    assert (got_a.col, got_a.row) == (0, 0)
    assert (got_b.col, got_b.row) == (2, 1)
    assert (got_c.col, got_c.row) == (4, 3)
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
