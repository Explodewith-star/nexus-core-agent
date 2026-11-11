"""表情面板的几何与「哪一格是哪个表情」。

面板**不在 UIA 树里**（实测整棵树 140 个节点，没有一个格子），所以只能靠截图。
几何是量出来的（`panel-fav-final.png`，1320×1154 窗口坐标，**❤收藏 tab**）：

```text
第一格中心 (232, 459)   节距 132×133   5 列 × 3 行
底部 tab 行 y≈1038：搜索 ≈200 / 默认表情 ≈267 / ❤收藏 334 / 贴纸包 ≈400
工具栏「发送表情(Alt+E)」≈ (483, 1105)（相对窗口）
```

坐标全部是**窗口相对**的，调用方加上 `gui.origin_x/origin_y` 再点击。

## 必须用 wx_click，不能用 send_input_click

微信渲染子窗口 ``MMUIRenderSubWindowHW`` 带 ``WS_EX_TRANSPARENT``，
``WindowFromPoint`` 命中的是 Qt 主窗口而不是渲染层，模拟点击会**穿透**——
实测点会话列表和「更多」按钮（都在左侧、有 UIA 元素）能生效，点右侧聊天区
（UIA 树里是空的）完全没反应，连 hover 变色都没有。``gui.wx_click`` 会在点击
前后临时去掉该样式，是唯一可靠的路径。

## 为什么是 132 而不是 66

「所有表情」tab 是 10 列 × 66，**❤收藏 tab 的格子正好是它的 2 倍大**
（5 列 × 132）。2026-11-10 之前这里用的是原生表情的几何，于是收藏面板上
每一格都裁到了半个表情加隔壁的留白，8 个收藏全部 ``panel_not_confident``。

## 为什么不是「找最像的那格」而是「相对比较」

绝对阈值不可靠：实测 80 个原生表情里，最像的一对**不同**表情余弦相似度 0.904。
所以判定是**在同一格里比较「哪张目录表情最能解释它」**：目标必须既超过绝对
阈值，又比第二名高出 ``MATCH_MARGIN`` 才允许发。缝太窄就不发（宁可少发一个表情，
不能发错一个）。收藏 tab 实测：命中 0.87~0.99、同格第二名 0.13~0.53，
所以 gap 才是主要判据，绝对分只做底线。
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
#: 单格最高分下限。收藏 tab 实测命中 0.873~0.994（最低的是「准备战斗」那只猫），
#: 从这里往下留一点余量；真正的把关靠下面的 MATCH_MARGIN。
MATCH_THRESHOLD = 0.86
#: 目标比"同格第二名"至少要高这么多，否则视为认不准。
#: 收藏 tab 实测命中格 gap 在 0.38~0.86，误配格 gap 都 < 0.15，所以 0.15 卡在空档。
MATCH_MARGIN = 0.15
#: 下面这组常量是按 **960 高的窗口** 量的（换算见 :func:`panel_point`）。
#: 2026-11-10 真机窗口是 1320×1154，写死 y 会落在输入框上方。
#: 面板贴底展开，所以底部元素换算规则是「距底距离不变」。
_REF_HEIGHT = 960
#: ❤收藏 tab 的首格中心与节距（实测列中心 232/363/495/629/759、行中心 459/592）。
GRID_FIRST_CENTER = (232, 265)
GRID_PITCH = 132
GRID_COLUMNS = 5
GRID_ROWS = 3
#: 单格裁切边长：收藏格子 132×133，取 104 既包住整张表情又不碰隔壁。
CELL_BOX = 104
#: 底部 tab 行与工具栏按钮。**同样是 960 基准**，1154 高窗口实测分别是 1038 / 1105，
#: 距底 116 / 49，换算后一致。
FAVORITES_TAB = (334, 844)
SMILEY_BUTTON = (483, 911)
_OFFSETS = (-4, 0, 4)


def panel_point(point: tuple[int, int], height: int) -> tuple[int, int]:
    """把 960 高窗口下的坐标换算到实际窗口高度。宽度不变（一直是 1320）。"""
    x, y = point
    return x, height - (_REF_HEIGHT - y)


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


def cell_centers(
    offset: tuple[int, int] = (0, 0), *, height: int = _REF_HEIGHT
) -> list[tuple[int, int, int, int]]:
    first_x, first_y = panel_point(GRID_FIRST_CENTER, height)
    return [
        (
            col,
            row,
            first_x + col * GRID_PITCH + offset[0],
            first_y + row * GRID_PITCH + offset[1],
        )
        for row in range(GRID_ROWS)
        for col in range(GRID_COLUMNS)
    ]


def cell_marks(screen: Image.Image) -> list[tuple[int, int, int, int, tuple[float, ...]]]:
    """整屏一次算出所有格子的指纹（截图有抖动，所以在几个偏移里取信息量最大的那次）。“

    高度取**截图自身的高度**：调用方截的就是微信渲染窗口，两者一致。
    """
    half = CELL_BOX // 2
    best: dict[tuple[int, int], tuple[int, int, int, int, tuple[float, ...], float]] = {}
    for dy in _OFFSETS:
        for dx in _OFFSETS:
            for col, row, x, y in cell_centers((dx, dy), height=screen.height):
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
    """在面板上为 ``md5`` 选出可信的一格；认不准返回 None（宁可不发）。

    抗抖动的偏移要在**打分这一层**枚举，不能在 :func:`cell_marks` 里按
    "信息量最大"预选一格：截图抖 2~4px 时，信息量最大的那次往往是**含隔壁
    格子边缘**的那次，指纹偏离本格表情，分数反而掉到阈值以下
    （2026-11-10 实测：离线对静态图能到 0.969 的「尴尬流汗」，线上按 mass
    选偏移只剩 <0.86）。这里对每个偏移各算一遍，取分数最高的那个候选。
    """
    target = next((mark for key, mark in catalog if key == md5), None)
    if target is None:
        LOGGER.info("sticker.not_in_catalog md5=%s", md5[:8])
        return None
    others = [mark for key, mark in catalog if key != md5]
    half = CELL_BOX // 2
    best: PanelMatch | None = None
    for dy in _OFFSETS:
        for dx in _OFFSETS:
            for col, row, x, y in cell_centers((dx, dy), height=screen.height):
                box = (x - half, y - half, x + half, y + half)
                if box[0] < 0 or box[1] < 0 or box[2] > screen.width or box[3] > screen.height:
                    continue
                mark = fingerprint_image(screen.crop(box))
                if mark is None:
                    continue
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
