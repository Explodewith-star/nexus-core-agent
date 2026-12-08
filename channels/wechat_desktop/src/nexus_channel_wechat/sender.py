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
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Protocol

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.foreground import is_send_safe
from nexus_channel_wechat.members import GroupMembers
from nexus_channel_wechat.stickers import StickerEntry
from nexus_channel_wechat.submission_guard import check_submission

LOGGER = logging.getLogger("nexus.channel.wechat.sender")

#: 微信「文件传输助手」没有 wxid 映射，按会话名直接搜索
_FILE_HELPER_IDS = frozenset({"filehelper", "文件传输助手"})

#: 群聊里别人的消息在库里带 ``wxid_xxx:\n`` 前缀，屏幕上显示时没有它。
_GROUP_BODY_PREFIX = re.compile(r"^[A-Za-z0-9_.@-]{3,}:\n")


def visible_text(content: str) -> str:
    """把库里那条 ``content`` 还原成**屏幕上显示的字**。

    取不到可靠文本就返回空串（调用方退回普通发送）：图片/表情/引用/卡片在库里
    是 XML，屏幕上却是缩略图，拿 XML 去按文字找行只会白跑一趟。
    """
    text = _GROUP_BODY_PREFIX.sub("", content or "", count=1).strip()
    if not text or text.startswith("<"):
        return ""
    return text[:200]


@dataclass(frozen=True, kw_only=True)
class SendResult:
    ok: bool
    detail: str = ""
    confirmed: bool = False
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
    def send_text(
        self,
        conversation_id: str,
        text: str,
        *,
        mention_channel_user_ids: tuple[str, ...] = (),
    ) -> SendResult: ...

    def send_sticker(self, conversation_id: str, md5: str) -> SendResult: ...

    def send_quote(self, conversation_id: str, text: str, target_text: str) -> SendResult: ...

    def quote_target(self, message_id: str) -> str: ...

    def favorite_sticker(self, conversation_id: str, md5: str) -> SendResult: ...


class DrySender:
    """只记录，不触碰微信。"""

    def send_text(
        self,
        conversation_id: str,
        text: str,
        *,
        mention_channel_user_ids: tuple[str, ...] = (),
    ) -> SendResult:
        at = f"[@ {','.join(mention_channel_user_ids)}] " if mention_channel_user_ids else ""
        LOGGER.info("[dry] -> %s: %s%s", conversation_id, at, text.replace("\n", " ⏎ "))
        return SendResult(ok=True, detail="dry-run", dry_run=True)

    def send_sticker(self, conversation_id: str, md5: str) -> SendResult:
        LOGGER.info("[dry] -> %s: [表情 %s]", conversation_id, md5[:8])
        return SendResult(ok=True, detail="dry-run", dry_run=True)

    def send_quote(self, conversation_id: str, text: str, target_text: str) -> SendResult:
        LOGGER.info(
            "[dry] 引用 %r -> %s: %s",
            target_text[:12],
            conversation_id,
            text.replace("\n", " ⏎ "),
        )
        return SendResult(ok=True, detail="dry-run", dry_run=True)

    def quote_target(self, message_id: str) -> str:
        # dry 模式读不到微信库，也就无法按文字定位；返回空串等于"不引用"。
        return ""

    def favorite_sticker(self, conversation_id: str, md5: str) -> SendResult:
        LOGGER.info("[dry] 收藏 %s 的表情 %s", conversation_id, md5[:8])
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
        #: vendor 模块本身（启动时导入一次）。
        self._wechatauto: Any = None
        #: 收藏表情目录（md5 + 指纹）。为空就等于"没有表情可发"。
        self._stickers: tuple[StickerEntry, ...] = ()
        # 一次只发一条：多步写动作不能被插队
        self._lock = threading.RLock()
        self._name_cache: dict[str, str] = {}
        #: 群成员显示名（真 @ 用）。按群缓存，见 ``members.GroupMembers``。
        self._members_obj: Any = None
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

        self._wechatauto = wechatauto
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
        self._members_obj = GroupMembers(self._db) if self._db is not None else None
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
        self._wechatauto = None

    def _ocr_ready(self) -> bool:
        """这个 GUI 能不能做 OCR（决定 @ 是否可行）。

        问 **GUI 自己**而不是去 import vendor：测试注入的是 fake GUI，
        真去 load_wechatauto 会导入真 vendor、碰到微信与临时文件。
        fake 没有这个方法时按"能用"处理，@ 路径照旧（它们是离线用例）。
        """
        probe = getattr(self._gui, "ocr_ready", None)
        if probe is None:
            return True
        try:
            return bool(probe())
        except Exception as exc:
            LOGGER.warning("OCR 可用性探测失败：%s", exc)
            return False

    # ------------------------------------------------------------------ 发送
    def send_text(
        self,
        conversation_id: str,
        text: str,
        *,
        mention_channel_user_ids: tuple[str, ...] = (),
    ) -> SendResult:
        with self._lock:
            if mention_channel_user_ids:
                return self._send_with_mention(
                    conversation_id, str(text or "").strip(), tuple(mention_channel_user_ids)
                )
            return self._send_text(conversation_id, str(text or "").strip())

    def send_sticker(self, conversation_id: str, md5: str) -> SendResult:
        with self._lock:
            return self._send_sticker(conversation_id, str(md5 or "").strip().lower())

    def favorite_sticker(self, conversation_id: str, md5: str) -> SendResult:
        """把**当前会话最新一条消息**（如果是表情）收进收藏夹。

        成功判据只有一个：``kFavEmoticonOrderTable`` 里出现了这个 md5。
        微信点完右键菜单不会有任何回调，**没出现就是没成功**，如实返回失败。

        不做重试：重试等于再右键一次，菜单可能叠在一起，而"这张没收进去"
        远好于"反复操作界面"。

        定位方式的取舍：微信没有"按 md5 找到某条表情气泡"的入口，所以右键的是
        **当前会话最新一行**——她刚收到这张图，它就在那儿。如果最新一行不是表情，
        菜单里没有「添加到表情」，或者回读对不上，两条路径都只是失败，
        不会误收别的图。
        """
        with self._lock:
            return self._favorite_sticker(conversation_id, str(md5 or "").strip().lower())

    def send_quote(self, conversation_id: str, text: str, target_text: str) -> SendResult:
        with self._lock:
            return self._send_quote(
                conversation_id,
                str(text or "").strip(),
                str(target_text or "").strip(),
            )

    def quote_target(self, message_id: str) -> str:
        """把一条入站消息的**屏幕上那行字**取出来，供 UIA 按文字定位。
        为什么按文字而不是按消息对象：微信的引用菜单是右键某条**已渲染的**消息，
        vendor 只能按可见文本找行（``_find_message_row_by_text``）。

        取不到就返回空串，调用方退回普通发送。**安全方向是"少引一次"，
        不是"引错人"**——群里引用错一条比不引用糟得多。

        只接受纯文本：图片/表情/语音/卡片在库里的 content 是 XML 或引用结构，
        屏幕上显示的是缩略图，拿它去匹配只会白跑一趟。
        """
        chat_id, _, tail = message_id.rpartition(":")
        if not chat_id or not tail.isdigit() or self._db is None:
            return ""
        try:
            row = self._db.get_message_row(chat_id, int(tail))
        except Exception as exc:
            LOGGER.warning("引用定位失败：%s", type(exc).__name__)
            return ""
        return visible_text(str((row or {}).get("content") or ""))

    # -- 给语音发送器等旁路用的只读入口 --------------------------------
    @property
    def gui(self) -> Any:
        return self._gui

    @property
    def db(self) -> Any:
        return self._db

    def uia(self) -> Any:
        """取 UIA 引擎（可能为 None）。窗口未物化时返回 None，由调用方决定放弃。"""
        if self._gui is None:
            return None
        try:
            return self._gui._get_uia()
        except Exception as exc:
            LOGGER.debug("UIA 引擎不可用：%s", exc)
            return None

    def resolve_display_name(self, chat_id: str) -> str:
        return self._resolve_display_name(chat_id)

    @property
    def ui_lock(self) -> threading.RLock:
        return self._lock

    def ensure_target(self, display_name: str) -> tuple[bool, str]:
        return self._ensure_target_chat(display_name)

    def restore_foreground(self) -> None:
        self._restore_foreground()

    def _favorite_sticker(self, chat_id: str, md5: str) -> SendResult:
        """右键当前会话最新一条消息 →「添加到表情」→ **回读收藏表**确认。

        三道闸，缺一不可：

        1. ``sticker_favorite_enabled``：默认关。收藏是**永久性账号改动**
           （收藏夹只增不减），默认方向必须是"判断了但没动"。
        2. ``sticker_dry_run``：dry 只做定位与菜单判断，不点「添加到表情」。
        3. **回读**：点完立刻查 ``kFavEmoticonOrderTable``，没出现这个 md5 就是失败。

        dry 一律不碰右键菜单：菜单一旦打开就要有人关它，而现在没有安全的关闭
        方式（全局 Esc 会打到前台窗口，2026-11-09 关掉过用户的微信主窗口）。
        """
        from nexus_channel_wechat.stickers import favorite_md5s

        if not self._config.sticker_favorite_enabled:
            return SendResult(ok=False, detail="sticker_favorite_disabled", declined=True)
        if not md5:
            return SendResult(ok=False, detail="sticker_md5_missing", declined=True)
        if self._gui is None or self._db is None:
            return SendResult(ok=False, detail="发送后端未就绪", declined=True)
        if md5 in set(favorite_md5s(self._db)):
            # 已经在收藏夹里：什么也不做，也算成功（幂等）。
            return SendResult(ok=True, detail="already_favorited")
        if self._config.sticker_dry_run:
            LOGGER.warning(
                "表情收藏 dry-run：不触碰微信界面（本会收藏 md5=%s）。"
                "真收请把 NEXUS_CHANNEL_STICKER_DRY_RUN 设为 false",
                md5[:8],
            )
            return SendResult(ok=False, detail="dry_run_offline", declined=True)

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

        vendor = self._wechatauto
        if vendor is None:
            return SendResult(ok=False, detail="vendor 未就绪", declined=True)
        # **UIA 驱动不在 GUI 对象上**：``WeChatGUI`` 只持有 ``self._uia``，真正入口是
        # ``_get_uia()``（惰性创建 + 自愈）。2026-11-25 首次真机验证把方法调在 GUI 上，
        # ``hasattr`` 判假 → 直接返回 ``no-message``，日志看起来像"右键不到消息"，
        # 与真实原因（调错对象）完全对不上。
        uia = None
        getter = getattr(self._gui, "_get_uia", None)
        if callable(getter):
            try:
                uia = getter()
            except Exception as exc:
                LOGGER.warning("表情收藏：UIA 引擎不可用 %s", type(exc).__name__)
        if uia is None:
            return SendResult(ok=False, detail="uia_not_ready", declined=True)
        try:
            point = uia._right_click_latest_row(display)
        except Exception as exc:
            LOGGER.warning("表情收藏：右键最新一行失败 %s", type(exc).__name__)
            point = None
        if point is None:
            return SendResult(ok=False, detail="no-message：右键不到最新一条消息", declined=True)
        try:
            item = uia._uia_find_menu_item("添加到表情")
        except Exception as exc:
            LOGGER.warning("表情收藏：找菜单项失败 %s", type(exc).__name__)
            item = None
        if item is None:
            # 最新一条不是表情（菜单里没有这一项）。**不猜**、不换一条再试。
            return SendResult(ok=False, detail="no-favorite-item：最新一条不是表情", declined=True)
        try:
            rect = item.BoundingRectangle
            uia._click_at(int((rect.left + rect.right) // 2), int((rect.top + rect.bottom) // 2))
        except Exception as exc:
            LOGGER.warning("表情收藏：点击菜单项失败 %s", type(exc).__name__)
            return SendResult(ok=False, detail="favorite_click_failed", declined=True)

        # 回读是**唯一**的成功判据。收藏表是微信自己的事实来源。
        try:
            landed = md5 in set(favorite_md5s(self._db))
        except Exception:
            landed = False
        if not landed:
            LOGGER.warning("表情收藏：回读未命中 md5=%s（当作失败，不重试）", md5[:8])
            return SendResult(ok=False, detail="favorite_not_landed", declined=True)
        LOGGER.info("表情收藏成功 md5=%s", md5[:8])
        return SendResult(ok=True, detail="favorited")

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
            return SendResult(ok=False, detail="发送后端未就绪", retryable=True)

        if self._config.sticker_dry_run:
            # **dry 一律不碰界面**：曾经为了"自检"在 dry 里开面板再按 Esc 收起，
            # 那两下全局 Esc 把用户的微信窗口关了（2026-11-09 真机事故）。
            # 要自检请跑 scripts/probe_sticker_panel.py（人工盯着跑）。
            LOGGER.warning(
                "表情 dry-run：不触碰微信界面（本会发 md5=%s）。"
                "验证面板定位请跑 scripts/probe_sticker_panel.py；"
                "真发请把 NEXUS_CHANNEL_STICKER_DRY_RUN 设为 false",
                md5[:8],
            )
            return SendResult(ok=False, detail="dry_run_offline", declined=True)

        if self._config.skip_when_fullscreen:
            safe, why = is_send_safe(skip_fullscreen=True)
            if not safe:
                return SendResult(ok=False, detail=why, skipped=True)

        display = self._resolve_display_name(chat_id)
        if not display:
            return SendResult(ok=False, detail="无法解析会话显示名", retryable=True)
        if self._config.verify_target_chat:
            if chat_id not in _FILE_HELPER_IDS:
                try:
                    known_ids = set(self._db.chat_ids_for_display_name(display))
                except Exception:
                    return SendResult(ok=False, detail="sticker_target_identity_unavailable")
                if known_ids != {chat_id}:
                    return SendResult(
                        ok=False, detail="sticker_target_identity_uncertain", declined=True
                    )
            ok_target, detail = self._ensure_target_chat(display)
            if not ok_target:
                return SendResult(ok=False, detail=f"目标会话校验失败：{detail}", retryable=True)

        self_id = str(getattr(self._db, "wxid", "") or "")
        if not self_id:
            return SendResult(ok=False, detail="sticker_confirmation_unavailable")
        try:
            before = self._sticker_message_watermark(chat_id)
        except Exception:
            LOGGER.exception("读取表情发送前的消息位置失败")
            return SendResult(ok=False, detail="sticker_confirmation_unavailable")

        from nexus_channel_wechat.sticker_panel import choose_cell

        catalog = [(entry.md5, entry.fingerprint) for entry in self._stickers]
        match = None
        opened = False
        attempting_click = False
        clicked_after = 0
        try:
            # **表情路径必须 keep_topmost=False**。``ensure_visible`` 默认把微信设成
            # HWND_TOPMOST，而 2026-11-10 真机实测：窗口处于 TOPMOST 时右侧聊天区的
            # 点击（哪怕走 wx_click）也不生效，取消置顶后立刻恢复正常。
            # 文字走 UIA 不受影响，所以只有这一条路径需要放宽置顶。
            if not self._gui.ensure_visible(keep_topmost=False):
                return SendResult(ok=False, detail="微信窗口不可见", retryable=True)
            if not self._open_sticker_panel():
                return SendResult(ok=False, detail="sticker_panel_click_blocked", skipped=True)
            opened = True
            match = choose_cell(self._grab_window(), catalog, md5)
            if match is None:
                # 认不准就不发：发错一个表情比少发一个难解释得多。
                return SendResult(ok=False, detail="panel_match_uncertain", declined=True)
            # 点之前再抓一次：面板展开动画会让坐标漂移。
            again = choose_cell(self._grab_window(), catalog, md5)
            if again is None or (again.x, again.y) != (match.x, match.y):
                return SendResult(ok=False, detail="panel_moved", declined=True)
            if self._config.verify_target_chat:
                current = self._gui._get_uia().current_chat()
                if current != display:
                    opened = False
                    return SendResult(ok=False, detail="sticker_target_changed", skipped=True)
            if (decline := check_submission()) is not None:
                return decline
            attempting_click = True
            clicked_after = int(time.time())
            if not self._click(match.x, match.y):
                return SendResult(ok=False, detail="sticker_click_blocked", skipped=True)
            # 微信点表情即发、面板随之收起；**不要再点按钮**，那会把面板又打开。
            opened = False
        except Exception as exc:
            # 已经点过就说不清了：绝不重试。
            LOGGER.error("表情发送异常：%s", exc)
            return SendResult(
                ok=False, detail="sticker_click_failed", retryable=not attempting_click
            )
        finally:
            if opened:
                self._close_sticker_panel()
            self._restore_foreground()

        if not self._confirm_sticker(chat_id, self_id, md5, before, clicked_after):
            return SendResult(ok=False, detail="sticker_click_unconfirmed", retryable=False)
        self.sent += 1
        LOGGER.info("已发表情 → %s（cell=(%d,%d)）", display, match.row, match.col)
        return SendResult(ok=True, confirmed=True, detail=f"sticker cell=({match.row},{match.col})")

    def _sticker_message_watermark(self, chat_id: str) -> int:
        rows = self._db.get_messages(chat_id, limit=1)
        return max((int(row["sort_seq"]) for row in rows), default=-1)

    def _confirm_sticker(
        self, chat_id: str, self_id: str, md5: str, after: int, clicked_after: int
    ) -> bool:
        from nexus_channel_wechat.local_stickers import sticker_md5_from_row
        from nexus_channel_wechat.media_codec import ImageDecodeError

        for delay in (0.0, 0.25, 0.5, 1.0):
            time.sleep(delay)
            try:
                rows = self._db.get_messages(chat_id, limit=12)
                for row in rows:
                    if (
                        int(row["sort_seq"]) <= after
                        or int(row["create_time"]) < clicked_after
                        or row.get("sender_username") != self_id
                        or row.get("type") != "动画表情"
                    ):
                        continue
                    try:
                        if sticker_md5_from_row(row, group_sender_id=self_id) == md5:
                            return True
                    except ImageDecodeError:
                        continue
            except Exception:
                LOGGER.debug("回读表情发送结果失败", exc_info=True)
        return False

    def _grab_window(self) -> Any:
        box = (
            self._gui.origin_x,
            self._gui.origin_y,
            self._gui.origin_x + self._gui.render_w,
            self._gui.origin_y + self._gui.render_h,
        )
        return self._gui._grab_screen(box)

    def _open_sticker_panel(self) -> bool:
        from nexus_channel_wechat.sticker_panel import (
            FAVORITES_TAB,
            SMILEY_BUTTON,
            panel_point,
        )

        # 坐标是按 960 高量的，实际窗口高度不同时必须换算（实测 1154）。
        height = self._gui.render_h
        if not self._click(*panel_point(SMILEY_BUTTON, height)):
            return False
        time.sleep(self._jitter.uniform(0.8, 1.2))
        if not self._click(*panel_point(FAVORITES_TAB, height)):
            self._close_sticker_panel()
            return False
        time.sleep(self._jitter.uniform(0.6, 0.9))
        return True

    def _close_sticker_panel(self) -> None:
        """把面板收起来：**点同一个按钮切换**，绝不发全局按键。

        2026-11-09 真机事故：原先用 ``keybd_event`` 连按两次 Esc 收面板，
        那两下是**发给当前前台窗口**的——用户的微信主窗口因此被关掉。
        按钮就在我们自己刚点开的位置，再点一次即可收起，且不会波及别的窗口。
        """
        from nexus_channel_wechat.sticker_panel import SMILEY_BUTTON, panel_point

        try:
            if self._gui is None:
                return
            self._click(*panel_point(SMILEY_BUTTON, self._gui.render_h))
            time.sleep(0.4)
        except Exception as exc:
            LOGGER.debug("收起表情面板失败：%s", exc)

    def _click(self, rel_x: int, rel_y: int) -> bool:
        """点渲染窗口内的相对坐标。**必须走 ``wx_click``**。

        微信渲染子窗口 ``MMUIRenderSubWindowHW`` 带 ``WS_EX_TRANSPARENT``，
        ``WindowFromPoint`` 命中的是 Qt 主窗口而不是渲染层，直接用
        ``send_input_click`` 会**穿透**过去。2026-11-10 真机实测：
        同一套坐标点左侧会话列表、「更多」按钮（都有 UIA 元素）能生效，
        点右侧聊天区的表情按钮完全没反应——连 hover 变色都没有，
        8 个收藏表情全部 ``panel_not_confident``。``wx_click`` 会在点击前后
        临时摘掉该样式，这是唯一可靠的路径。
        """
        return self._gui.wx_click(self._gui.origin_x + rel_x, self._gui.origin_y + rel_y) is True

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
            if (decline := check_submission()) is not None:
                return decline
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
        return SendResult(
            ok=ok, detail=detail, retryable=retryable, confirmed=ok and self._config.send_verify
        )

    def _send_with_mention(self, chat_id: str, text: str, targets: tuple[str, ...]) -> SendResult:
        """在群里**真 @ 一个人**再发正文。

        与"正文里写 @名字"的本质区别：微信的真提及是消息上的 ``atuserlist``，
        由客户端在"选中成员"时写入；纯文本的 ``@名字`` 对方收不到提醒，
        界面上也不点蓝。所以这里走 vendor 的 ``at_member``：输入 ``@`` →
        成员弹层 → 选中 → 输入正文 → 发送。

        三道保护，都指向同一个原则——**宁可少 @ 一次，也不能 @ 错人**：

        * 目标不在该群成员表里 → 退回普通文本（她说的人不在这里）；
        * 只处理**第一段**文字（分条时 @ 挂在第一条上，与引用同一条规矩）；
        * 发完**回读验证**：那条消息的 ``atuserlist`` 里必须真有目标 wxid。
          对不上只记 WARNING（已经发出去了，绝不能重试——重试就是发两遍）。
        """
        started = time.time()
        if not text:
            return SendResult(ok=False, detail="空消息，未发送", retryable=True)
        if not chat_id.endswith("@chatroom") or not targets:
            return self._send_text(chat_id, text)

        if self._config.skip_when_fullscreen:
            safe, why = is_send_safe(skip_fullscreen=True)
            if not safe:
                LOGGER.info("本轮跳过发送：%s", why)
                self.skipped += 1
                return SendResult(ok=False, detail=why, skipped=True, retryable=True)
        if self._gui is None:
            return SendResult(ok=False, detail="发送后端未初始化", retryable=True)

        target = targets[0]
        member = ""
        if self._members_obj is not None:
            member = self._members_obj.display_name(chat_id, target)
        if not member:
            # 他不在这个群里（或读不到成员表）：@ 做不到，但话还得说出去。
            LOGGER.warning("目标不在该群成员表里，改普通发送：chat=%s target=%s", chat_id, target)
            return self._send_text(chat_id, text)
        if not self._ocr_ready():
            # OCR 是 @ 的必需品（弹层只能靠它定位）。缺了就别开始：
            # 打到一半失败会留下悬空的成员弹层，而且**整条回复会丢**——
            # 2026-11-25 实测 6 条已生成的回复就因为这一步抛异常被 ACK 掉。
            LOGGER.warning(
                "OCR 不可用（缺 winsdk？），本条改普通发送：chat=%s target=%s", chat_id, target
            )
            return self._send_text(chat_id, text)

        display = self._resolve_display_name(chat_id)
        if not display:
            self.failed += 1
            return SendResult(
                ok=False, detail=f"无法解析会话显示名（chat_id={chat_id}）", retryable=True
            )
        if self._config.verify_target_chat:
            ok_target, detail = self._ensure_target_chat(display)
            if not ok_target:
                LOGGER.error("拒绝发送 → %s：%s", display, detail)
                self.failed += 1
                return SendResult(ok=False, detail=f"目标会话校验失败：{detail}", retryable=True)

        try:
            self._type_delay(len(text))
            if (decline := check_submission()) is not None:
                return decline
            resp = self._gui.at_member(member, text, who=display)
        except Exception as exc:
            # 与普通发送同一条规矩：弹层/点击中途异常时无法判断是否已发出
            LOGGER.error("@ 发送异常 → %s：%s", display, exc)
            self.failed += 1
            return SendResult(ok=False, detail=f"异常：{exc}", retryable=False)
        finally:
            self._restore_foreground()

        ok, detail, retryable = self._judge(resp)
        if not ok and retryable:
            # 弹层没找到人 / 输入框没聚焦：**确定一个字都没发出去**。
            # 这时必须立刻退回普通文本——否则这条回复会卡在"@ 重试"里，
            # 而用户看到的是"它不回我"。发出去少一个 @，远好过整句丢掉。
            LOGGER.warning("@ 未发出，退回普通发送：%s", detail)
            return self._send_text(chat_id, text)
        if ok:
            self.sent += 1
            confirmed = self._mention_confirmed(chat_id, target)
            if confirmed is False:
                LOGGER.warning(
                    "@ 未落到 atuserlist：chat=%s target=%s（消息已发出，不重试）",
                    chat_id,
                    target,
                )
                detail = f"{detail}；mention_unverified"
            else:
                LOGGER.info(
                    "已发送（真 @ %s）→ %s（%.1fs，已验证=%s）",
                    member,
                    display,
                    time.time() - started,
                    "n/a" if confirmed is None else "yes",
                )
            return SendResult(
                ok=True, detail=detail, retryable=False, confirmed=self._config.send_verify
            )
        self.failed += 1
        LOGGER.warning("@ 发送失败 → %s：%s（retryable=%s）", display, detail, retryable)
        return SendResult(ok=False, detail=detail, retryable=retryable)

    def _mention_confirmed(self, chat_id: str, target: str) -> bool | None:
        """回读她刚发的那条消息，看 ``atuserlist`` 里有没有目标 wxid。

        这是"真 @ 成功"的**唯一硬证据**——界面上看不出区别（都可以显示成
        ``@某人``），只有消息源里的 atuserlist 能证明对方会不会收到提醒。

        ``None`` = 读不到（没有库 / 库还没同步到这条），此时不冤枉也不确认。
        """
        if self._db is None:
            return None
        try:
            rows = self._db.get_messages(chat_id, limit=5)
        except Exception as exc:
            LOGGER.debug("回读 @ 结果失败：%s", exc)
            return None
        self_id = ""
        with contextlib.suppress(Exception):
            self_id = str(getattr(self._db, "wxid", "") or "")
        if not self_id:
            return None
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            if str(row.get("sender_username") or "") != self_id:
                continue
            source = str(row.get("source") or "")
            # 最新一条自己发的消息就足以判定：她一条只发一次，不重试。
            return bool(source) and target in source
        return None

    def _send_quote(self, chat_id: str, text: str, target_text: str) -> SendResult:
        """引用一条已有消息再回复（微信右键 →「引用」）。

        与普通文字走同一套护栏：全屏保护 / 目标会话校验 / 打字节奏 / 回读确认。
        **失败可以退回普通发送**：除了"已操作发送但未确认"那种不确定态
        （由 ``_judge`` 判成不可重试），其余失败都发生在回车之前。
        """
        started = time.time()
        if not text or not target_text:
            return SendResult(ok=False, detail="引用缺少正文或目标", retryable=True)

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
            self.failed += 1
            return SendResult(
                ok=False, detail=f"无法解析会话显示名（chat_id={chat_id}）", retryable=True
            )

        if self._config.verify_target_chat:
            ok_target, detail = self._ensure_target_chat(display)
            if not ok_target:
                LOGGER.error("拒绝引用发送 → %s：%s", display, detail)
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
            if (decline := check_submission()) is not None:
                return decline
            resp = self._gui.quote_msg_uia(
                text,
                who=display,
                target_text=target_text,
                verify=self._config.send_verify,
            )
        except Exception as exc:
            LOGGER.error("引用发送异常 → %s：%s", display, exc)
            self.failed += 1
            # 异常时无法判断是否已点击，按"不确定"处理，绝不重试
            return SendResult(ok=False, detail=f"异常：{exc}", retryable=False)
        finally:
            self._restore_foreground()

        ok, detail, retryable = self._judge(resp)
        elapsed = time.time() - started
        if ok:
            self.sent += 1
            LOGGER.info("已引用发送 → %s（%.1fs）", display, elapsed)
        else:
            self.failed += 1
            LOGGER.warning("引用发送失败 → %s：%s（retryable=%s）", display, detail, retryable)
        return SendResult(
            ok=ok, detail=detail, retryable=retryable, confirmed=ok and self._config.send_verify
        )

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

        # **读当前会话之前必须先 ensure_window**。2026-11-10 真机日志里每次
        # 发送都是「当前会话是「None」，切换到「X」」——于是每次都要重切会话，
        # 而 open_chat 会去点会话列表，用户看到的就是鼠标反复戳同一行。
        # 根因是窗口未激活时 chat_input 这个 EditControl 还没物化，Name 读不到。
        # open_chat 内部第一步就是 ensure_window，所以"切完再读"反而读得到。
        # 这里只激活窗口，不最小化任何窗口（那是 ensure_visible 的事）。
        try:
            uia.ensure_window(wake=False)
        except Exception as exc:
            LOGGER.debug("ensure_window 失败（继续尝试读当前会话）：%s", exc)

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
