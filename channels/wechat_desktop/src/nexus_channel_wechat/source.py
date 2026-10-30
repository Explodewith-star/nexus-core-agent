"""消息来源实现。

* ``FixtureSource``：从 JSON 文件读取，用于无微信环境下的联调与测试；
* ``WechatDbSource``：包装 ``wechatauto.WeChatDB`` 的只读库访问。

``wechatauto`` **不随本仓库分发**，通过 ``NEXUS_CHANNEL_WECHATAUTO_PATH``
指向本地副本（见 README）。缺失时不要静默降级，直接报错。
"""

from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any, cast

from nexus_channel_wechat.messages import RawMessage

LOGGER = logging.getLogger("nexus.channel.wechat.source")

#: 公众号/系统账号前缀，通道层直接忽略
_IGNORED_PREFIXES = ("gh_", "weixin", "fmessage", "medianote", "floatbottle")


#: 包内自带的 vendor 副本。默认用它，与任何外部项目无关。
BUNDLED_VENDOR = Path(__file__).resolve().parents[2] / "vendor"


class VendorUnavailableError(RuntimeError):
    """wechatauto 不可用（路径不存在或导入失败）。"""


def resolve_vendor_path(configured: str = "") -> Path:
    """确定 vendor 目录。

    默认使用**包内副本** ``channels/wechat_desktop/vendor``，因此本通道与
    fishDev 之类的外部项目没有任何运行时依赖。``NEXUS_CHANNEL_WECHATAUTO_PATH``
    只在临时对比或调试别的副本时才需要设置。
    """
    return Path(configured).expanduser().resolve() if configured else BUNDLED_VENDOR


def load_wechatauto(vendor_path: str = "") -> ModuleType:
    """把 vendor 目录加入 ``sys.path`` 后导入 ``wechatauto``。

    这里不做任何"降级为模拟数据"的兜底——静默降级会让线上问题难以发现。
    """
    path = resolve_vendor_path(vendor_path)
    if not (path / "wechatauto").is_dir():
        raise VendorUnavailableError(f"目录下找不到 wechatauto 包：{path}")

    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

    import wechatauto  # 必须在 sys.path 调整后导入

    return cast(ModuleType, wechatauto)


class FixtureSource:
    """按顺序吐出 fixture 中的消息，第二次 ``poll`` 返回空。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._consumed = False

    def describe(self) -> str:
        return f"fixture:{self._path.name}"

    def poll(self) -> list[RawMessage]:
        if self._consumed:
            return []
        self._consumed = True

        payload: Any = json.loads(self._path.read_text(encoding="utf-8"))
        items = payload.get("messages", []) if isinstance(payload, dict) else payload
        return [RawMessage(**item) for item in items]


class WechatDbSource:
    """基于 ``wechatauto.WeChatDB`` 的只读增量读取。

    ``db`` 可注入（测试用），生产环境通过 :meth:`open` 创建。
    """

    def __init__(
        self,
        db: Any,
        *,
        self_wxid: str = "",
        whitelist: tuple[str, ...] = (),
        startup_backlog_seconds: int = 120,
        session_limit: int = 60,
        message_limit: int = 25,
    ) -> None:
        self._db = db
        self._self_wxid = self_wxid
        self._whitelist = whitelist
        self._backlog_seconds = startup_backlog_seconds
        self._session_limit = session_limit
        self._message_limit = message_limit
        self._cursors: dict[str, int] = {}
        self._primed = False

    @classmethod
    def open(cls, vendor_path: str = "", **kwargs: Any) -> WechatDbSource:
        wechatauto = load_wechatauto(vendor_path)
        return cls(wechatauto.WeChatDB(), **kwargs)

    def describe(self) -> str:
        account = getattr(self._db, "wxid", "")
        return f"wechat-db:{account or 'unknown'}"

    # ------------------------------------------------------------------ 轮询
    def poll(self) -> list[RawMessage]:
        cutoff = time.time() - max(0, self._backlog_seconds)
        out: list[RawMessage] = []

        try:
            sessions = self._db.get_sessions(limit=self._session_limit)
        except Exception as exc:
            LOGGER.warning("读取会话列表失败：%s", exc)
            return []

        for session in sessions:
            chat_id = str(session.get("username") or "")
            if not chat_id or chat_id.startswith(_IGNORED_PREFIXES):
                continue
            if self._whitelist and chat_id not in self._whitelist:
                continue

            cursor = self._cursors.get(chat_id)
            rows = self._read_messages(chat_id)
            chat_name = str(session.get("nick_name") or session.get("remark") or chat_id)
            is_group = chat_id.endswith("@chatroom")

            newest = cursor or 0
            for row in rows:
                local_id = int(row.get("local_id") or 0)
                create_time = int(row.get("create_time") or 0)
                newest = max(newest, local_id)

                if cursor is not None and local_id <= cursor:
                    continue
                if not self._primed and create_time and create_time < cutoff:
                    continue

                out.append(
                    self._to_raw(row, chat_id=chat_id, chat_name=chat_name, is_group=is_group)
                )

            if newest:
                self._cursors[chat_id] = newest

        self._primed = True
        out.sort(key=lambda message: (message.create_time, message.local_id))
        return out

    # ------------------------------------------------------------------ 内部
    def _read_messages(self, chat_id: str) -> list[dict[str, Any]]:
        try:
            rows: Any = self._db.get_messages(chat_id, limit=self._message_limit)
        except Exception as exc:
            LOGGER.debug("读取会话 %s 失败：%s", chat_id, exc)
            return []
        return [row for row in rows if isinstance(row, dict)]

    def _to_raw(
        self, row: dict[str, Any], *, chat_id: str, chat_name: str, is_group: bool
    ) -> RawMessage:
        content = str(row.get("content") or "")
        return RawMessage(
            chat_id=chat_id,
            chat_name=chat_name,
            is_group=is_group,
            sender_id=str(row.get("sender_username") or ""),
            sender_name=str(row.get("nick_name") or ""),
            local_id=int(row.get("local_id") or 0),
            create_time=int(row.get("create_time") or 0),
            text=content,
            msg_type=str(row.get("type") or "text"),
            mentions_me=bool(self._self_wxid) and f"@{self._self_wxid}" in content,
            quotes_me=bool(self._self_wxid) and self._self_wxid in content,
            raw_content=content,
        )
