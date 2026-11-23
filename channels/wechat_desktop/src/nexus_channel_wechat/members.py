"""群成员显示名（真 @ 的前提）。

**为什么需要它**：微信的真提及是消息里的 ``atuserlist``，由微信在"选中成员"时
生成；正文里拼一个 ``@李孬蛋`` 只是纯文本，被 @ 的人**收不到提醒**。而选中成员
需要一个"微信在这个群里显示的名字"——备注优先、其次群昵称/昵称，同一个人
在不同群里可能叫不同名字。

**为什么只点查一个群**：``get_group_members`` 是按 ``chat_room`` + ``chatroom_member``
读一个群的成员行，不枚举所有群、不点界面。反风控清单禁止的是"遍历大量会话"，
这条查询和读一条消息的量级一样。

**为什么带 TTL**：成员变动（进群/退群/改群昵称）不频繁，而每次发送都查一次
本地库没必要。60 秒足够让"刚进群的人"在下一轮被看到，又不会在连发时反复查。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

LOGGER = logging.getLogger("nexus.channel.wechat.members")

#: 成员表缓存时长（秒）。见模块文档。
DEFAULT_TTL_SECONDS = 60.0


class GroupMembers:
    """``chatroom_wxid -> {wxid: 群显示名}``，带 TTL 缓存。"""

    def __init__(self, db: Any, *, ttl_seconds: float = DEFAULT_TTL_SECONDS) -> None:
        self._db = db
        self._ttl = ttl_seconds
        self._cache: dict[str, tuple[float, dict[str, str]]] = {}
        #: 测试注入，生产用 ``time.monotonic``。
        self._now: Callable[[], float] = time.monotonic

    def display_names(self, chatroom_wxid: str) -> dict[str, str]:
        """整群的名字表；读不到返回空字典（调用方据此降级为普通文本）。"""
        if not chatroom_wxid:
            return {}
        cached = self._cache.get(chatroom_wxid)
        if cached is not None and self._now() - cached[0] < self._ttl:
            return cached[1]
        names = self._load(chatroom_wxid)
        if names:
            self._cache[chatroom_wxid] = (self._now(), names)
        return names

    def display_name(self, chatroom_wxid: str, channel_user_id: str) -> str:
        """这个人在这个群里显示成什么；不在群里/**名字不唯一**时返回空串。

        名字不唯一就直接放弃 @：微信的成员弹层按名字匹配，两个人都叫「洋哥」时
        选中谁是"谁先被 OCR 到"，那就是 @ 错人。而 @ 错人比不 @ 糟得多——
        它会把一句本该对 A 说的话推到 B 面前，且事后只能从 atuserlist 才看得出来。
        """
        if not channel_user_id:
            return ""
        names = self.display_names(chatroom_wxid)
        name = names.get(channel_user_id, "")
        if not name:
            return ""
        if list(names.values()).count(name) > 1:
            LOGGER.warning(
                "群内同名，放弃 @：chat=%s target=%s name=%s",
                chatroom_wxid,
                channel_user_id,
                name,
            )
            return ""
        return name

    def _load(self, chatroom_wxid: str) -> dict[str, str]:
        getter = getattr(self._db, "get_group_members", None)
        if not callable(getter):
            return {}
        try:
            rows = getter(chatroom_wxid) or []
        except Exception as exc:  # 读本地库失败只是"不知道名字"，不该影响发送
            LOGGER.debug("读取群成员失败 %s: %s", chatroom_wxid, exc)
            return {}
        names: dict[str, str] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            wxid = str(row.get("username") or "")
            if not wxid:
                continue
            # 微信里看到的顺序：我给的备注 > 群昵称/昵称。
            # vendor 的 get_group_members 只回 nick_name / remark，
            # 有群昵称时会体现在 nick_name 上。
            display = (
                str(row.get("remark") or "").strip() or str(row.get("nick_name") or "").strip()
            )
            if display:
                names[wxid] = display
        return names
