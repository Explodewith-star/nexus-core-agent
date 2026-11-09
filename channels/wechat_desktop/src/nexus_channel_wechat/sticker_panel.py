"""表情面板的几何与「哪一格是哪个表情」。

面板**不在 UIA 树里**（实测整棵树 140 个节点，没有一个格子），所以只能靠截图。
几何是量出来的（`panel_open2.png`，1320×960 窗口坐标）：

```text
第一格中心 (197, 290)   节距 66×66   10 列 × 8 行
底部 tab 行 y≈851：搜索 275 / 默认表情 ≈305 / ❤收藏 ≈334 / 贴纸包 …
工具栏「发送表情(Alt+E)」≈ (483, 911)（相对窗口）
```

坐标全部是**窗口相对**的，调用方加上 `gui.origin_x/origin_y` 再点击。

## 为什么不是「找最像的那格」而是「相对比较」

绝对阈值不可靠：实测 80 个原生表情里，最像的一对**不同**表情余弦相似度 0.904，
而同一张表情从 60px 缩到 512px 再算只有 0.936——中间只剩 0.03 的缝。
所以判定改成**在同一格里比较"哪张目录表情最能解释它"**：目标必须既超过绝对
阈值，又比第二名高出 `MARGIN` 才允许发。缝太窄就不发（宁可少发一个表情，
不能发错一个）。
"""

from __future__ import annotations

import io
import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass

from PIL import Image, UnidentifiedImageError

LOGGER = logging.getLogger("nexus.channel.wechat.sticker_panel")

SIDE = 16
#: 单格最高分下限（实测同图缩放往返 0.936，不同表情最高 0.904）。
MATCH_THRESHOLD = 0.93
#: 目标比"同格第二名"至少要高这么多，否则视为认不准。
MATCH_MARGIN = 0.04
GRID_FIRST_CENTER = (197, 290)
GRID_PITCH = 66
GRID_COLUMNS = 10
GRID_ROWS = 8
CELL_BOX = 60
FAVORITES_TAB = (334, 851)
SMILEY_BUTTON = (483, 911)
_OFFSETS = (-4, 0, 4)


@dataclass(frozen=True, kw_only=True)
class PanelMatch:
    col: int
    row: int
    x: int
    y: int
    score: float
    margin: float


def _trim(image: Image.Image) -> Image.Image:
    """按"非白像素"裁掉留白，并把透明区域贴到白底上。

    面板格子里的表情是缩小的、四周有留白；本地表情图是贴边的。不裁掉留白，
    同一张表情在两侧的指纹会差出一截。透明像素直接转灰会把透明区当黑，
    所以先贴白底。
    """
    canvas = Image.new("RGB", image.size, (255, 255, 255))
    rgba = image.convert("RGBA")
    canvas.paste(rgba, mask=rgba.split()[3])
    gray = canvas.convert("L")
    mask = gray.point(lambda value: 255 if value < 247 else 0)
    box = mask.getbbox()
    return gray.crop(box) if box else gray


def fingerprint_image(image: Image.Image) -> tuple[float, ...] | None:
    """图片 -> 16×16 灰度、零均值单位范数指纹。"""
    try:
        small = _trim(image).resize((SIDE, SIDE), Image.Resampling.LANCZOS)
        values = list(small.tobytes())
    except (OSError, ValueError):
        return None
    if not values:
        return None
    mean = sum(values) / len(values)
    centered = [value - mean for value in values]
    norm = math.sqrt(sum(value * value for value in centered))
    if norm <= 1e-6:
        return None
    return tuple(value / norm for value in centered)


def fingerprint(data: bytes) -> tuple[float, ...] | None:
    try:
        with Image.open(io.BytesIO(data)) as image:
            return fingerprint_image(image)
    except (UnidentifiedImageError, OSError, ValueError):
        return None


def similarity(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=False))


def cell_centers(offset: tuple[int, int] = (0, 0)) -> list[tuple[int, int, int, int]]:
    return [
        (
            col,
            row,
            GRID_FIRST_CENTER[0] + col * GRID_PITCH + offset[0],
            GRID_FIRST_CENTER[1] + row * GRID_PITCH + offset[1],
        )
        for row in range(GRID_ROWS)
        for col in range(GRID_COLUMNS)
    ]


def cell_marks(screen: Image.Image) -> list[tuple[int, int, int, int, tuple[float, ...]]]:
    """整屏一次算出所有格子的指纹（截图有抖动，所以在几个偏移里取信息量最大的那次）。"""
    half = CELL_BOX // 2
    best: dict[tuple[int, int], tuple[int, int, int, int, tuple[float, ...], float]] = {}
    for dy in _OFFSETS:
        for dx in _OFFSETS:
            for col, row, x, y in cell_centers((dx, dy)):
                box = (x - half, y - half, x + half, y + half)
                if box[0] < 0 or box[1] < 0 or box[2] > screen.width or box[3] > screen.height:
                    continue
                mark = fingerprint_image(screen.crop(box))
                if mark is None:
                    continue
                mass = sum(abs(value) for value in mark)
                current = best.get((col, row))
                if current is None or mass > current[5]:
                    best[(col, row)] = (col, row, x, y, mark, mass)
    return [(col, row, x, y, mark) for col, row, x, y, mark, _ in best.values()]


def locate(screen: Image.Image, target: tuple[float, ...]) -> tuple[int, int, int, int, float]:
    """最像目标的那一格（不判断可信度，仅供调试与单测）。"""
    best = (-1, -1, -1, -1, -2.0)
    for col, row, x, y, mark in cell_marks(screen):
        score = similarity(mark, target)
        if score > best[4]:
            best = (col, row, x, y, score)
    return best


def choose_cell(
    screen: Image.Image,
    catalog: Sequence[tuple[str, tuple[float, ...]]],
    md5: str,
    *,
    threshold: float = MATCH_THRESHOLD,
    margin: float = MATCH_MARGIN,
) -> PanelMatch | None:
    """在面板上为 ``md5`` 选出可信的一格；认不准返回 None（宁可不发）。"""
    target = next((mark for key, mark in catalog if key == md5), None)
    if target is None:
        LOGGER.info("sticker.not_in_catalog md5=%s", md5[:8])
        return None
    others = [mark for key, mark in catalog if key != md5]
    best: PanelMatch | None = None
    for col, row, x, y, mark in cell_marks(screen):
        score = similarity(mark, target)
        rival = max((similarity(mark, other) for other in others), default=-1.0)
        # 目标在这一格里必须明显强过任何别的目录表情：这才是"认准了"。
        gap = score - rival
        if score < threshold or gap < margin:
            continue
        if best is None or score > best.score:
            best = PanelMatch(col=col, row=row, x=x, y=y, score=score, margin=gap)
    if best is None:
        LOGGER.warning("sticker.panel_not_confident md5=%s", md5[:8])
    else:
        LOGGER.info(
            "sticker.panel_match md5=%s cell=(%d,%d) score=%.3f margin=%.3f",
            md5[:8],
            best.col,
            best.row,
            best.score,
            best.margin,
        )
    return best
