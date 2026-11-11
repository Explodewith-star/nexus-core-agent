"""人工监督的表情面板探针：验证「哪一格是哪张表情」。

**它会操作微信界面**（打开表情面板、切到❤收藏、再点一下收起），所以必须由人盯着跑，
不要在自动回复运行时跑——两边同时动鼠标会互相打架。

它**不会点任何表情格**，也不会发消息；除了两次同一个按钮的点击，不改窗口状态。

用法（在 `channels/wechat_desktop` 下）::

    uv run python scripts/probe_sticker_panel.py --out C:/tmp/panel.png
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.media_keys import KeyScope, MediaKeyStore
from nexus_channel_wechat.media_setup import running_client_identity
from nexus_channel_wechat.source import load_wechatauto
from nexus_channel_wechat.sticker_panel import (
    FAVORITES_TAB,
    SMILEY_BUTTON,
    choose_cell,
    panel_point,
)
from nexus_channel_wechat.stickers import build_catalog, load_labels

REPO = Path(__file__).resolve().parents[3]


def load_env() -> None:
    env_file = REPO / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def main() -> int:
    parser = argparse.ArgumentParser(description="表情面板定位探针（人工监督）")
    parser.add_argument("--out", type=Path, default=None, help="把面板截图存到这里")
    args = parser.parse_args()

    load_env()
    config = ChannelConfig.from_env()
    if config.send_backend != "dry":
        print("当前 SEND_BACKEND 不是 dry；探针只做只读检查，仍会开关面板，继续请确认。")
    gui = load_wechatauto(config.wechatauto_path).WeChatGUI()
    uia = gui._get_uia()
    if not uia or not uia.ensure_window(wake=True, timeout=20.0):
        print("微信窗口未就绪")
        return 2
    # **不能置顶**：窗口处于 HWND_TOPMOST 时，右侧聊天区（表情按钮所在）
    # 的点击会失效（2026-11-10 实测，连 hover 变色都没有）；
    # 收尾还要把被最小化的遮挡窗口还原。
    if not gui.ensure_visible(keep_topmost=False):
        print("微信窗口不可见")
        return 2

    version, session = running_client_identity()
    scope = KeyScope(config.self_wxid, config.channel_instance_id, version, session)
    store = MediaKeyStore(Path(config.media_key_file))
    store.load(scope)
    db = load_wechatauto(config.wechatauto_path).WeChatDB()

    from nexus_channel_wechat.local_stickers import LocalStickerReader

    reader = LocalStickerReader(store, scope, identity=lambda: (version, session))

    def read(md5: str) -> tuple[bytes, ...]:
        return reader.read_quoted(db, md5, chat_id="", create_time=0)

    catalog = build_catalog(db, read, load_labels(config.sticker_catalog_file))
    if not catalog:
        print("表情目录为空（收藏未读到素材）")
        return 1

    def click(rel: tuple[int, int]) -> None:
        gui._input.send_input_click(gui.origin_x + rel[0], gui.origin_y + rel[1])

    # 坐标是按 960 高量的，实际窗口高度不同时必须换算（实测 1154）。
    height = gui.render_h
    box = (gui.origin_x, gui.origin_y, gui.origin_x + gui.render_w, gui.origin_y + gui.render_h)
    marks = [(entry.md5, entry.fingerprint) for entry in catalog]
    report: list[str] = []
    report.append(f"窗口 render={gui.render_w}x{gui.render_h}")
    try:
        click(panel_point(SMILEY_BUTTON, height))
        time.sleep(1.2)
        click(panel_point(FAVORITES_TAB, height))
        time.sleep(1.0)
        shot = gui._grab_screen(box)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            shot.save(args.out)
            report.append(f"面板截图 -> {args.out}")
        for entry in catalog:
            match = choose_cell(shot, marks, entry.md5)
            if match is None:
                report.append(f"  {entry.key} {entry.label or '(无标签)':<6} 认不准（不会发）")
            else:
                report.append(
                    f"  {entry.key} {entry.label or '(无标签)':<6} "
                    f"cell=({match.row},{match.col}) score={match.score:.3f} "
                    f"margin={match.margin:.3f}"
                )
    finally:
        # 只点同一个按钮收起，绝不发全局按键（曾经那两下 Esc 关掉了用户的微信窗口）。
        click(panel_point(SMILEY_BUTTON, height))
        # 还原被 ensure_visible 最小化的遮挡窗口，否则用户的前台程序会被一直吞掉。
        gui.release_foreground()
    print("\n".join(report))
    print(f"\n目录 {len(catalog)} 个，能定位 {sum(1 for line in report if 'cell=' in line)} 个")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
