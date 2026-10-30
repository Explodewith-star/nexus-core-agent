"""wechatauto —— Windows 微信 4.x 客户端本地驱动（裁剪版）。

上游：wechatauto-replica 1.2.7.0
    https://github.com/fanyuantaier/wechatauto-replica
    License: Apache-2.0（见同目录 LICENSE）

本副本为 fishbot 自研方案的通道底座，做了如下裁剪：

* 移除 ``guia``：依赖 ``winsdk``，而 winsdk 在 Python 3.14 上没有 wheel；
* 移除 ``moment`` / ``moment_observer``：朋友圈抓取，依赖 cv2 / pyautogui；
* 移除 ``accessibility``：顶层 import numpy，本方案用不到。

保留能力：SQLCipher 数据库直读（db）、UIA 收发（wx / ui / sender）、
拟人节奏节流（rhythm）、媒体下载（media）、撤回防护（recall）。

fishbot 增量（以 ``+fishbot`` 标记，便于上游 diff）：
* ``db._msg_row_to_dict`` 额外返回 ``source``（群 @ 名单）；
* ``uia_driver.quote_message`` / ``guia.quote_msg_uia`` 支持 UIA 引用回复。
"""

from __future__ import annotations

from . import rhythm

# 先完整加载 ui 子包：ui.chatbox 与 msgs.base 互相引用，
# 若从 msgs 侧进入会触发 partially initialized 循环导入。
from . import ui  # noqa: F401  isort:skip

from .wx import WeChat, Chat, Listener
from .param import WxParam, WxResponse, PROJECT_NAME
from .logger import wxlog
from .db import WeChatDB, GroupMemberWatcher, auto_detect_db_dir, list_accounts
from .media import MediaDownloader
from .recall import RecallGuard
from .guia import (
    WeChatGUI,
    quick_send,
    quick_send_file,
    quick_send_image,
    quick_reply,
    WinInput,
    ScreenOCR,
)
from .exceptions import (
    NetWorkError,
    WechatautoError,
    WechatautoNoteLoadTimeoutError,
    WechatautoUINotFoundError,
    WechatautoNotLoggedInError,
)
from .utils.lock import LockManager, uilock
from .msgs import (
    Message,
    BaseMessage,
    HumanMessage,
    TextMessage,
    ImageMessage,
    VideoMessage,
    VoiceMessage,
    FileMessage,
    QuoteMessage,
    LinkMessage,
    LocationMessage,
    PersonalCardMessage,
    OtherMessage,
    SystemMessage,
    FriendMessage,
    SelfMessage,
    parse_msg,
)

__version__ = "1.2.7.0+fishbot"

__all__ = [
    "WeChat",
    "Chat",
    "Listener",
    "WxParam",
    "WxResponse",
    "PROJECT_NAME",
    "wxlog",
    "rhythm",
    "WeChatDB",
    "GroupMemberWatcher",
    "auto_detect_db_dir",
    "list_accounts",
    "MediaDownloader",
    "RecallGuard",
    "WeChatGUI",
    "quick_send",
    "quick_send_file",
    "quick_send_image",
    "quick_reply",
    "WinInput",
    "ScreenOCR",
    "NetWorkError",
    "WechatautoError",
    "WechatautoNoteLoadTimeoutError",
    "WechatautoUINotFoundError",
    "WechatautoNotLoggedInError",
    "LockManager",
    "uilock",
    "Message",
    "BaseMessage",
    "HumanMessage",
    "TextMessage",
    "ImageMessage",
    "VideoMessage",
    "VoiceMessage",
    "FileMessage",
    "QuoteMessage",
    "LinkMessage",
    "LocationMessage",
    "PersonalCardMessage",
    "OtherMessage",
    "SystemMessage",
    "FriendMessage",
    "SelfMessage",
    "parse_msg",
]
