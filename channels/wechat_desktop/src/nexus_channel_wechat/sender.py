"""出站发送。

沿用 fishDev 的**三态语义**：``ok`` / ``skipped`` / ``failed``，
并且把 failed 再分成「确定没发出」与「不确定是否发出」——后者绝不可重试。

UIA 发送的本质是「往当前打开的输入框里打字」，因此每条消息发送前必须
走完四道关：

1. **前台体检**：正在全屏打游戏/开会时不抢焦点；
2. **会话解析**：平台的 ``conversation_id`` 是微信 ``chat_id``，
   而 ``send_msg`` 要的是会话显示名，必须查库转换；
3. **会话硬校验**：读 ``uia.current_chat()``，不是目标会话就切，
   切不过去**直接放弃**——发错人是不可撤销的；
4. **落库回读确认**：``verify=True`` 让 vendor 层核对消息是否真的进了数据库。

第 3、4 条来自 DR-006；第 2 条是本项目特有的（平台会话标识与微信显示名
不是一回事，fishDev 不需要这层因为它们直接用显示名）。
"""

from __future__ import annotations

import contextlib
import logging
import random
import threading
import time
from dataclasses import dataclass
from typing import Any, Protocol

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.foreground import is_send_safe
from nexus_channel_wechat.stickers import StickerEntry

LOGGER = logging.getLogger("nexus.channel.wechat.sender")

#: 微信「文件传输助手」没有 wxid 映射，按会话名直接搜索
_FILE_HELPER_IDS = frozenset({"filehelper", "文件传输助手"})


@dataclass(frozen=True, kw_only=True)
class SendResult:
    ok: bool
    detail: str = ""
    dry_run: bool = False
    skipped: bool = False
    declined: bool = False
    """主动放弃：表情未启用 / 面板上认不准那张表情。

    既不是"失败待重试"，也不是"跳过等会儿再发"——是**决定不发**。
    上层只记 INFO，不重试、不进熔断。
    """
    retryable: bool = True
    """失败后是否可以安全重试。

    **只有"确定没发出去"才允许 True。** UIA 的本质是往当前窗口打字：
    窗口不可见、会话校验失败、输入框没定位到——这些可以确定对方没收到，
    重试是安全的。但一旦点过发送、只是**数据库未确认**，消息可能已经在
    对方那里了，此时重试就是发两遍。

    上游 fishbot 的经验：曾把"已操作发送但数据库未确认"当成功，结果
    上层以为发出了、对方什么也没收到；反过来当普通失败去重试，就会
    重复骚扰。两种错都踩过，所以必须单独一档。
    """


class OutboundSender(Protocol):
    def send_text(self, conversation_id: str, text: str) -> SendResult: ...

    def send_sticker(self, conversation_id: str, md5: str) -> SendResult: ...


class DrySender:
    """只记录，不触碰微信。"""

    def send_text(self, conversation_id: str, text: str) -> SendResult:
        LOGGER.info("[dry] -> %s: %s", conversation_id, text.replace("\n", " ⏎ "))
        return SendResult(ok=True, detail="dry-run", dry_run=True)

    def send_sticker(self, conversation_id: str, md5: str) -> SendResult:
        LOGGER.info("[dry] -> %s: [表情 %s]", conversation_id, md5[:8])
        return SendResult(ok=True, detail="dry-run", dry_run=True)


class UiaSender:
    """真实发送。

    构造时不碰微信（便于无微信环境下实例化），``start()`` 才导入 vendor。
    """

    def __init__(self, config: ChannelConfig) -> None:
        self._config = config
        self._gui: Any = None
        self._db: Any = None
        self._rhythm: Any = None
        #: 收藏表情目录（md5 + 指纹）。为空就等于"没有表情可发"。
        self._stickers: tuple[StickerEntry, ...] = ()
        # 一次只发一条：多步写动作不能被插队
        self._lock = threading.RLock()
        self._name_cache: dict[str, str] = {}
        # 非加密随机是刻意的：拟人抖动需要"可复现的不均匀"，密码学安全的
        # 随机数分布过于均匀，反而不像真人打字节奏。S311 在此不适用。
        self._jitter = random.Random()  # noqa: S311
        self.sent = 0
        self.failed = 0
        self.skipped = 0

    def use_stickers(self, stickers: tuple[StickerEntry, ...]) -> None:
        """注入收藏表情目录（由组合根在拿到媒体密钥后构建）。"""
        self._stickers = stickers
        LOGGER.info("表情目录已装载：%d 个", len(stickers))

    # ------------------------------------------------------------------ 生命周期
    def start(self, db: Any = None) -> None:
        """初始化发送后端。``db`` 可传入 reader 的 WeChatDB 复用密钥与缓存。"""
        from nexus_channel_wechat.source import load_wechatauto

        # 必须经 load_wechatauto：它负责把 vendor 目录加入 sys.path。
        # 直接 import 会 ModuleNotFoundError（vendor 不在安装路径里）。
        wechatauto = load_wechatauto(self._config.wechatauto_path)

        try:
            wechatauto.rhythm.set_profile(self._config.rhythm)
            LOGGER.info("拟人节奏档位 = %s", self._config.rhythm)
        except Exception as exc:
            LOGGER.warning("设置节奏档位 %s 失败：%s", self._config.rhythm, exc)
        self._rhythm = wechatauto.rhythm

        self._gui = wechatauto.WeChatGUI()
        if db is not None:
            # 复用同一个 WeChatDB，避免为回读确认再扫一遍进程内存
            with contextlib.suppress(Exception):
                self._gui._cached_db = db
        self._db = db or self._open_db()
        self._warm_up_uia()
        LOGGER.info("UIA 发送后端就绪")

    def _open_db(self) -> Any:
        from nexus_channel_wechat.source import load_wechatauto

        try:
            wechatauto = load_wechatauto(self._config.wechatauto_path)
            return wechatauto.WeChatDB()
        except Exception as exc:
            LOGGER.warning("获取 WeChatDB 失败（会话名解析将退化为直接用 id）：%s", exc)
            return None

    def is_ready(self) -> bool:
        if self._gui is None:
            return False
        try:
            return bool(self._gui.is_alive())
        except Exception:
            return False

    def _warm_up_uia(self, timeout: float = 30.0) -> bool:
        """热激活微信的 Qt accessibility gate，等控件树真正物化。

        微信 4.x 是 Qt 应用：``QAccessible`` 在响应 ``WM_GETOBJECT`` 之前会先看
        ``Weixin.dll`` 里一个运行时 active byte。**冷启动时它是 0，整棵 mmui
        子树根本不物化**，UIA 侧只能看到 ``Qt51514QWindowIcon`` +
        ``MMUIRenderSubWindowHW`` 空壳——实测整棵树 2 个节点、0 个 EditControl，
        与窗口大小无关（最大化前后一模一样）。

        vendor 的 ``accessibility.py`` 会扫出该 byte 的 RVA 并热写成 1，写完
        回读校验（树里出现 ``mmui::`` 节点才算成功）。首次扫 198MB 的
        ``Weixin.dll`` 约 8 秒，之后按「版本+大小+mtime」缓存到
        ``~/.wechatauto/gate_cache.json``，命中即零扫描。

        **必须在启动时完成，不能等第一条消息**：否则第一次
        ``current_chat()`` 正好撞上「字节刚写、树还没物化」，会被
        ``_ensure_target_chat`` 判成"打不开目标会话"而拒绝发送——这正是
        曾把根因误判成"窗口没最大化"的那次失败。
        """
        try:
            uia = self._gui._get_uia()
        except Exception as exc:
            LOGGER.warning("UIA 引擎初始化失败：%s", exc)
            return False
        if uia is None:
            LOGGER.warning("UIA 引擎不可用，发送时无法确认目标会话")
            return False

        try:
            ok = bool(uia.ensure_window(wake=True, timeout=timeout))
        except Exception as exc:
            LOGGER.warning("UIA 预热失败：%s", exc)
            return False

        if ok:
            LOGGER.info("UIA 控件树已就绪")
        else:
            LOGGER.warning("UIA 控件树未就绪（%.0fs 内未物化），发送会被目标会话校验拦下", timeout)
        return ok

    def close(self) -> None:
        self._gui = None
        self._db = None

    # ------------------------------------------------------------------ 发送
    def send_text(self, conversation_id: str, text: str) -> SendResult:
        with self._lock:
            return self._send_text(conversation_id, str(text or "").strip())

    def send_sticker(self, conversation_id: str, md5: str) -> SendResult:
        with self._lock:
            return self._send_sticker(conversation_id, str(md5 or "").strip().lower())

    def _send_sticker(self, chat_id: str, md5: str) -> SendResult:
        """从表情面板点一张收藏表情。

        四道关与文字相同（全屏保护 / 会话校验 / 节奏 / 回读确认），另加两道：
        **点击前的模板匹配**（面板布局是坐标不是控件，点错格就发出去了）与
        **dry 模式**（匹配完只记日志、不点）。

        微信点表情是"点了就发"，没有第二次确认，所以"认不准"必须等于"不发"。
        """
        if not self._config.sticker_send_enabled:
            return SendResult(ok=False, detail="sticker_send_disabled", declined=True)
        if not md5:
            return SendResult(ok=False, detail="sticker_md5_missing", declined=True)
        if not self._stickers:
            return SendResult(ok=False, detail="sticker_catalog_empty", declined=True)
        if not any(entry.md5 == md5 for entry in self._stickers):
            LOGGER.warning("表情不在目录里，放弃：%s", md5[:8])
            return SendResult(ok=False, detail="sticker_not_in_catalog", declined=True)
        if self._gui is None:
            return SendResult(ok=False, detail="发送后端未就绪", declined=True)

        if self._config.skip_when_fullscreen:
            safe, why = is_send_safe(skip_fullscreen=True)
            if not safe:
                return SendResult(ok=False, detail=why, skipped=True)

        display = self._resolve_display_name(chat_id)
        if not display:
            return SendResult(ok=False, detail="无法解析会话显示名", retryable=True)
        if self._config.verify_target_chat:
            ok_target, detail = self._ensure_target_chat(display)
            if not ok_target:
                return SendResult(ok=False, detail=f"目标会话校验失败：{detail}", retryable=True)

        match = None
        try:
            if not self._gui.ensure_visible():
                return SendResult(ok=False, detail="微信窗口不可见", retryable=True)
            self._open_sticker_panel()
            shot = self._grab_window()
            from nexus_channel_wechat.sticker_panel import choose_cell

            match = choose_cell(
                shot, [(entry.md5, entry.fingerprint) for entry in self._stickers], md5
            )
        except Exception as exc:
            LOGGER.warning("表情面板处理异常：%s", exc)
            return SendResult(ok=False, detail=f"面板异常：{exc}", retryable=True)
        finally:
            self._close_sticker_panel()

        if match is None:
            # 认不准就不发：发错一个表情比少发一个难解释得多。
            return SendResult(ok=False, detail="panel_match_uncertain", declined=True)

        if self._config.sticker_dry_run:
            LOGGER.warning(
                "表情 dry-run：本会点击 cell=(%d,%d) score=%.3f margin=%.3f md5=%s（未发送）",
                match.col,
                match.row,
                match.score,
                match.margin,
                md5[:8],
            )
            return SendResult(
                ok=False, detail=f"dry_run cell=({match.row},{match.col})", declined=True
            )

        try:
            self._open_sticker_panel()
            # 面板刚开时的布局与校验时一致；再抓一次确认坐标没变。
            shot = self._grab_window()
            from nexus_channel_wechat.sticker_panel import choose_cell

            again = choose_cell(
                shot, [(entry.md5, entry.fingerprint) for entry in self._stickers], md5
            )
            if again is None or (again.x, again.y) != (match.x, match.y):
                return SendResult(ok=False, detail="panel_moved", declined=True)
            self._click(match.x, match.y)
        except Exception as exc:
            # 已经点过就说不清了：绝不重试。
            return SendResult(ok=False, detail=f"点击异常：{exc}", retryable=False)
        finally:
            self._restore_foreground()

        self.sent += 1
        LOGGER.info("已发表情 → %s（cell=(%d,%d)）", display, match.row, match.col)
        return SendResult(ok=True, detail=f"sticker cell=({match.row},{match.col})")

    def _grab_window(self) -> Any:
        box = (
            self._gui.origin_x,
            self._gui.origin_y,
            self._gui.origin_x + self._gui.render_w,
            self._gui.origin_y + self._gui.render_h,
        )
        return self._gui._grab_screen(box)

    def _open_sticker_panel(self) -> None:
        from nexus_channel_wechat.sticker_panel import FAVORITES_TAB, SMILEY_BUTTON

        self._click(*SMILEY_BUTTON)
        time.sleep(self._jitter.uniform(0.8, 1.2))
        self._click(*FAVORITES_TAB)
        time.sleep(self._jitter.uniform(0.6, 0.9))

    def _close_sticker_panel(self) -> None:
        """Esc 收起面板。失败只记日志：面板开着不影响"这条没发"。"""
        try:
            for _ in range(2):
                self._press_escape()
                time.sleep(0.3)
        except Exception as exc:
            LOGGER.debug("收起表情面板失败：%s", exc)

    def _click(self, rel_x: int, rel_y: int) -> None:
        self._gui._input.send_input_click(self._gui.origin_x + rel_x, self._gui.origin_y + rel_y)

    @staticmethod
    def _press_escape() -> None:
        import ctypes

        user32 = ctypes.windll.user32
        user32.keybd_event(0x1B, 0, 0, 0)
        user32.keybd_event(0x1B, 0, 2, 0)

    def _send_text(self, chat_id: str, text: str) -> SendResult:
        started = time.time()
        if not text:
            return SendResult(ok=False, detail="空消息，未发送", retryable=True)

        if self._config.skip_when_fullscreen:
            safe, why = is_send_safe(skip_fullscreen=True)
            if not safe:
                LOGGER.info("本轮跳过发送：%s", why)
                self.skipped += 1
                return SendResult(ok=False, detail=why, skipped=True, retryable=True)

        if self._gui is None:
            return SendResult(ok=False, detail="发送后端未初始化", retryable=True)

        display = self._resolve_display_name(chat_id)
        if not display:
            # 不知道往哪个会话发 = 确定没发，可重试
            self.failed += 1
            return SendResult(
                ok=False, detail=f"无法解析会话显示名（chat_id={chat_id}）", retryable=True
            )

        # 微信 4.x 的 UIA 树要靠 vendor 的 accessibility gate 才能物化，
        # 这件事已在 start() 里预热完成。这里不再动窗口尺寸——真发失败的
        # 唯一可靠判据是 _ensure_target_chat 读不到目标会话。
        if self._config.verify_target_chat:
            ok_target, detail = self._ensure_target_chat(display)
            if not ok_target:
                LOGGER.error("拒绝发送 → %s：%s", display, detail)
                self.failed += 1
                return SendResult(ok=False, detail=f"目标会话校验失败：{detail}", retryable=True)

        try:
            self._type_delay(len(text))
            if self._config.verify_target_chat:
                ok_target, detail = self._ensure_target_chat(display)
                if not ok_target:
                    self.failed += 1
                    LOGGER.error("打字等待后目标会话校验失败 → %s：%s", display, detail)
                    return SendResult(
                        ok=False, detail=f"目标会话校验失败：{detail}", retryable=True
                    )
            resp = self._gui.send_msg(text, display, verify=self._config.send_verify, uia_only=True)
        except Exception as exc:
            LOGGER.error("发送异常 → %s：%s", display, exc)
            self.failed += 1
            # 抛异常时无法判断是否已点击，按"不确定"处理，绝不重试
            return SendResult(ok=False, detail=f"异常：{exc}", retryable=False)
        finally:
            self._restore_foreground()

        ok, detail, retryable = self._judge(resp)
        elapsed = time.time() - started
        if ok:
            self.sent += 1
            LOGGER.info("已发送 → %s（%.1fs）", display, elapsed)
        else:
            self.failed += 1
            LOGGER.warning("发送失败 → %s：%s（retryable=%s）", display, detail, retryable)
        return SendResult(ok=ok, detail=detail, retryable=retryable)

    # ------------------------------------------------------------------ 内部
    def _resolve_display_name(self, chat_id: str) -> str:
        """平台侧 ``conversation_id`` 是微信 ``chat_id``，发送接口要显示名。"""
        cached = self._name_cache.get(chat_id)
        if cached is not None:
            return cached

        name = ""
        if self._db is not None:
            try:
                if chat_id.endswith("@chatroom"):
                    name = self._db.group_id_to_name(chat_id) or ""
                else:
                    name = self._db.get_nickname(chat_id) or ""
            except Exception as exc:
                LOGGER.warning("解析会话名失败（%s）：%s", chat_id, exc)
                name = ""

        if not name and chat_id in _FILE_HELPER_IDS:
            name = "文件传输助手"
        if not name:
            # 联系人库偶发读失败时可暂用 id 搜索，但不能缓存这个临时兜底值；
            # 否则后续重试会一直用 wxid 搜索，永远不会重新解析出昵称。
            name = chat_id
        if name != chat_id:
            self._name_cache[chat_id] = name
        return name

    def _ensure_target_chat(self, display_name: str) -> tuple[bool, str]:
        """发前硬校验：当前打开的会话必须是目标会话。

        UIA 发送是"往当前输入框打字"，会话切错就会发到别人那儿。
        切不过去宁可放弃。
        """
        try:
            uia = self._gui._get_uia()
        except Exception as exc:
            return False, f"UIA 不可用：{exc}"
        if uia is None:
            return False, "UIA 引擎不可用（无法确认目标会话）"

        try:
            current = uia.current_chat()
        except Exception as exc:
            return False, f"读取当前会话失败：{exc}"

        if current == display_name:
            return True, str(current)

        LOGGER.info("当前会话是「%s」，切换到「%s」", current, display_name)
        try:
            if not uia.open_chat(display_name):
                return False, f"打不开目标会话（当前「{current}」）"
            after = uia.current_chat()
        except Exception as exc:
            return False, f"切换会话异常：{exc}"

        if after != display_name:
            return False, f"切换后仍是「{after}」，放弃发送"
        return True, str(after)

    def _restore_foreground(self) -> None:
        """发送收尾：取消微信置顶 + 还原被 vendor 最小化的遮挡窗口。

        vendor 的 ``ensure_visible()`` 为了保证截图/OCR 拿到的是微信画面，
        会把挡住它的窗口**最小化**，且**从不自动还原**（它的注释明确说
        "批量发送时中途还原会重新挡住微信，反而更慢"）。

        那是为批量发送优化的取舍。我们是"一次消息一次发送"，用户随时可能
        在写代码，所以每条发完必须还回去——否则每收到一条自动回复，
        用户的前台程序就被吞一次。

        失败只记日志：还原失败不该影响"消息已发出"这个事实，更不能让
        调用方误判为发送失败。
        """
        if not self._config.restore_foreground or self._gui is None:
            return
        try:
            restored = self._gui.release_foreground(with_blockers=True)
            if restored:
                LOGGER.info("已还原 %d 个被最小化的窗口", restored)
        except Exception as exc:
            LOGGER.debug("还原遮挡窗口失败：%s", exc)

    def _type_delay(self, char_count: int) -> None:
        """按字数模拟打字耗时，发送前等待。

        vendor 走「剪贴板 + Ctrl+V」，输入框是**瞬间**从空变成一整段文字的。
        真人打 191 个汉字要 2~5 分钟，而这条路径只要 0.35 秒——这个差异在
        客户端侧极其显眼，是最强的机器信号之一。

        无法改成逐字输入（输入法状态不可控、候选词会出错、失败率陡增），
        因此只能在粘贴前等待，让「收到消息 → 消息发出」的整体时长接近真人。
        这是**故意变慢**：回得慢只是显得冷淡，回得快得像机器会被风控盯上。
        """
        cps = self._config.typing_speed_cps
        if cps <= 0 or char_count <= 0:
            return
        base = char_count / cps
        # ±25% 抖动：真人打字速度不会每次都一样
        jittered = base * self._jitter.uniform(0.75, 1.25)
        seconds = min(jittered, self._config.typing_max_seconds)
        if seconds <= 0:
            return
        LOGGER.info("模拟打字 %.1fs（%d 字，%.1f 字/秒）", seconds, char_count, cps)
        time.sleep(seconds)

    @staticmethod
    def _judge(resp: Any) -> tuple[bool, str, bool]:
        """把 vendor 返回翻译成 (ok, detail, retryable)。

        **只有明确成功才算成功**；"已操作发送但数据库未确认"必须判为
        不可重试——那时消息可能已经在对方那里了。
        """
        if not isinstance(resp, dict):
            return False, f"返回类型异常：{type(resp).__name__}", False

        status = str(resp.get("status") or "")
        message = str(resp.get("message") or "")

        if status == "成功":
            return True, message, True

        if status != "失败":
            # 既不是成功也不是失败：返回格式异常，无法判断是否已发出，
            # 按"不确定"处理，绝不重试
            return False, f"返回格式异常（status={status!r}）", False

        data = resp.get("data")
        if isinstance(data, dict) and data.get("send_attempted") is True:
            return False, message or "已尝试发送，结果不确定", False
        if (
            isinstance(data, dict)
            and data.get("send_attempted") is False
            and message.startswith("安全发送已中止")
        ):
            return False, message, True
        if any(key in message for key in ("数据库未确认", "已操作发送", "安全发送已中止")):
            return False, message, False

        # 窗口不可见 / 会话没打开 / 输入框没定位：确定没发出去，可安全重试
        return False, message or "发送失败", True


def build_sender(config: ChannelConfig) -> OutboundSender:
    if config.send_backend == "dry":
        return DrySender()
    if config.send_backend == "uia":
        sender = UiaSender(config)
        sender.start()
        return sender
    raise ValueError(f"未知的 send_backend: {config.send_backend}")
