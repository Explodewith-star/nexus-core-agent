"""前台占用检测：决定"此刻能不能安全地操作微信界面"。

移植自 fishDev 的同名模块。这段逻辑不属于本项目的业务，但属于**安全护栏**，
因此照搬而非改写——任何"优化"都可能让它在关键时刻失效。

UIA 发送的底层是 ``SetForegroundWindow`` + ``SendInput``：它会**抢焦点**并
**发真实按键**。如果此刻正在全屏打游戏或开会：

* 微信被切到前台 → 游戏/会议掉焦点（可能最小化、暂停、掉帧）；
* 万一焦点没切过去，``Ctrl+V`` / ``Enter`` 就打在别的窗口里了。

因此发送前先看一眼前台窗口：全屏应用或命中黑名单进程时，本轮直接跳过。
**这是"宁可不发"的策略，不做任何偷偷切窗口的尝试。**
"""

from __future__ import annotations

import ctypes
import logging
import time
from collections.abc import Iterable
from ctypes import wintypes

LOGGER = logging.getLogger("nexus.channel.wechat.foreground")

_user32 = ctypes.WinDLL("user32", use_last_error=True)

_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.IsZoomed.argtypes = [wintypes.HWND]
_user32.IsZoomed.restype = wintypes.BOOL
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL

_SM_CXSCREEN = 0
_SM_CYSCREEN = 1

#: 这些前台进程不算"占用"（桌面、任务栏、微信自己）
_NEUTRAL_EXES = {
    "explorer.exe",
    "weixin.exe",
    "wechat.exe",
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "textinputhost.exe",
    "lockapp.exe",
}


def foreground_window() -> tuple[int, str, str]:
    """返回 (hwnd, 进程名小写, 窗口标题)。拿不到时返回 (0, "", "")。"""
    hwnd = int(_user32.GetForegroundWindow() or 0)
    if not hwnd:
        return 0, "", ""

    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

    exe = ""
    title = ""
    if pid.value:
        try:
            import psutil

            exe = (psutil.Process(pid.value).name() or "").lower()
        except Exception:
            LOGGER.debug("读取前台进程名失败", exc_info=True)
            exe = ""
    try:
        buf = ctypes.create_unicode_buffer(256)
        _user32.GetWindowTextW(hwnd, buf, 256)
        title = buf.value or title
    except Exception:
        LOGGER.debug("读取窗口标题失败", exc_info=True)
    return hwnd, exe, title


def is_fullscreen(hwnd: int) -> bool:
    """窗口是否铺满整个屏幕（全屏游戏、全屏视频）。"""
    if not hwnd or not _user32.IsWindowVisible(hwnd):
        return False
    rect = wintypes.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return False
    sw = _user32.GetSystemMetrics(_SM_CXSCREEN)
    sh = _user32.GetSystemMetrics(_SM_CYSCREEN)
    if sw <= 0 or sh <= 0:
        return False
    # 允许 2px 误差，兼容某些无边框全屏
    return rect.left <= 1 and rect.top <= 1 and rect.right >= sw - 1 and rect.bottom >= sh - 1


def is_send_safe(
    blocked_processes: Iterable[str] | None = None,
    skip_fullscreen: bool = True,
) -> tuple[bool, str]:
    """能否安全地操作微信界面。返回 (是否安全, 原因)。"""
    hwnd, exe, _title = foreground_window()
    if not hwnd:
        return True, ""

    if exe in _NEUTRAL_EXES or not exe:
        return True, ""

    blocked = {(b or "").strip().lower() for b in (blocked_processes or []) if b}
    # 允许写 "game" 也能匹配 "game.exe"
    if blocked and (exe in blocked or exe.removesuffix(".exe") in blocked):
        return False, f"前台是黑名单进程 {exe}"

    if skip_fullscreen and is_fullscreen(hwnd):
        return False, f"前台是全屏应用（{exe}），不抢焦点"

    return True, ""


_SW_MAXIMIZE = 3


def is_maximized(hwnd: int) -> bool:
    return bool(_user32.IsZoomed(wintypes.HWND(hwnd)))


def ensure_maximized(hwnd: int, *, settle: float = 0.6) -> tuple[bool, str]:
    """确保窗口已最大化。返回 (是否成功, 说明)。

    微信 4.x 主窗口是自绘的，**非最大化时大量控件根本不在 UIA 树里**。
    实测 3840x2160 屏幕上、窗口 1342x971 时：``back_to_chat_tab()`` 返回
    False，搜索按钮与搜索框都查不到，表现为"会话打不开 → 拒绝发送"。

    因此发送前必须先把窗口最大化。这里只动微信自己的窗口，不碰其他程序
    （vendor 的 ``ensure_visible`` 会最小化遮挡窗口，副作用太大）。
    """
    if not hwnd:
        return False, "拿不到窗口句柄"
    if is_maximized(hwnd):
        return True, "已最大化"
    try:
        _user32.ShowWindow(wintypes.HWND(hwnd), _SW_MAXIMIZE)
    except Exception as exc:
        return False, f"最大化失败：{exc}"
    time.sleep(settle)
    if is_maximized(hwnd):
        return True, "已最大化"
    return False, "最大化未生效（窗口可能被锁定或处于特殊状态）"
