"""消息来源实现。

* ``FixtureSource``：从 JSON 文件读取，用于无微信环境下的联调与测试；
* ``WechatDbSource``：包装 ``wechatauto.WeChatDB`` 的只读库访问。

``wechatauto`` **不随本仓库分发**，通过 ``NEXUS_CHANNEL_WECHATAUTO_PATH``
指向本地副本（见 README）。缺失时不要静默降级，直接报错。
"""

from __future__ import annotations

import io
import json
import logging
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from xml.etree.ElementTree import ParseError

import zstandard
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring

from nexus_channel_wechat.contact_lookup import ContactMatch, exact_contact_matches
from nexus_channel_wechat.media_keys import MediaKeyError
from nexus_channel_wechat.messages import RawMessage
from nexus_channel_wechat.policy import PolicyRefresher

LOGGER = logging.getLogger("nexus.channel.wechat.source")

#: 公众号/系统账号前缀，通道层直接忽略
_IGNORED_PREFIXES = ("gh_", "weixin", "fmessage", "medianote", "floatbottle")

#: 群消息正文的发送者前缀，形如 ``wxid_abc:\n`` 或 ``12345@chatroom:\n``。
#: 微信只在**别人**发的群消息上加这个前缀（自己发的没有），直接透传会让模型
#: 看到"wxid_zmc0nknlz49h22:\n我们能做到吗"，也会污染记忆抽取的原文。
_GROUP_SENDER_PREFIX = re.compile(r"\A(?P<sender>[A-Za-z0-9_\-@.]+):\r?\n")

#: 系统事件（撤回通知、群公告变更等）。它们没有真实发言人，正文是
#: ``<sysmsg>`` XML，当成用户消息上报会在历史里插进一个 ``unknown`` 发言人。
_SYSTEM_TYPES = frozenset({"系统消息"})
_SOURCE_LIMIT = 64 * 1024


def _mentioned_users(source: object) -> tuple[str, ...]:
    if not source:
        return ()
    try:
        if isinstance(source, bytes):
            if len(source) > _SOURCE_LIMIT:
                raise ValueError("mention_source_too_large")
            if source.startswith(b"\x28\xb5\x2f\xfd"):
                with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(source)) as stream:
                    source = stream.read(_SOURCE_LIMIT + 1)
            source = source.decode("utf-8")
        if not isinstance(source, str) or len(source.encode("utf-8")) > _SOURCE_LIMIT:
            raise ValueError("mention_source_invalid")
        root = fromstring(source)
        users = root.findtext(".//atuserlist") or ""
        return tuple(dict.fromkeys(user.strip() for user in users.split(",") if user.strip()))
    except (ValueError, UnicodeError, ParseError, DefusedXmlException, zstandard.ZstdError) as exc:
        LOGGER.warning("mention_source_invalid: %s", type(exc).__name__)
        return ()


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


def _strip_group_sender_prefix(content: str, sender_id: str) -> str:
    """去掉群消息正文开头的 ``发送者:\\n`` 前缀。

    只在前缀**确实是本条发送者**时才剥，避免误伤正文本身以
    ``something:\\n`` 开头的情况（例如人自己打的「注意:\\n」）。
    """
    if not sender_id:
        return content
    match = _GROUP_SENDER_PREFIX.match(content)
    if match is None or match.group("sender") != sender_id:
        return content
    return content[match.end() :]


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
        policy_refresher: PolicyRefresher | None = None,
        startup_backlog_seconds: int = 120,
        session_limit: int = 60,
        message_limit: int = 25,
        image_reader: Callable[[Any, RawMessage], bytes] | None = None,
        test_chat_id: str = "",
    ) -> None:
        self._db = db
        self._self_wxid = self_wxid
        self._whitelist = whitelist
        self._policy_refresher = policy_refresher
        # WeChat create_time is second-precision; keep the cutoff in the same unit.
        self._startup_cutoff = int(time.time()) - max(0, startup_backlog_seconds)
        self._session_limit = session_limit
        self._message_limit = message_limit
        self._cursors: dict[str, int] = {}
        self._self_names: tuple[str, ...] | None = None
        self._image_reader = image_reader
        self._test_chat_id = test_chat_id
        self._test_chat_session_found: bool | None = None
        self._test_chat_poll_count = 0

    @classmethod
    def open(cls, vendor_path: str = "", **kwargs: Any) -> WechatDbSource:
        wechatauto = load_wechatauto(vendor_path)
        return cls(wechatauto.WeChatDB(), **kwargs)

    def describe(self) -> str:
        account = getattr(self._db, "wxid", "")
        return f"wechat-db:{account or 'unknown'}"

    def resolve_contacts_exact(self, query: str) -> tuple[ContactMatch, ...]:
        """Resolve only exact nick/remark/WeChat-ID matches from the local contact DB."""
        return exact_contact_matches(self._db, query)

    def read_local_image(self, raw: RawMessage) -> bytes:
        if not raw.source_shard:
            raise ValueError("image_shard_missing")
        if not re.fullmatch(r"[A-Za-z0-9_.@-]+", raw.chat_id):
            raise ValueError("image_chat_invalid")
        if self._image_reader is None:
            raise MediaKeyError("media_keys_unconfigured")
        return self._image_reader(self._db, raw)

    # ------------------------------------------------------------------ 轮询
    def poll(self) -> list[RawMessage]:
        out: list[RawMessage] = []
        access_policy = (
            self._policy_refresher.current_policy() if self._policy_refresher is not None else None
        )

        try:
            sessions = self._db.get_sessions(limit=self._session_limit)
        except Exception as exc:
            if self._test_chat_id:
                LOGGER.error(
                    "source.test_chat_sessions_failed error_type=%s",
                    type(exc).__name__,
                )
            else:
                LOGGER.warning("读取会话列表失败：%s", exc)
            return []

        if self._test_chat_id:
            found = any(
                str(session.get("username") or "") == self._test_chat_id for session in sessions
            )
            if found != self._test_chat_session_found:
                LOGGER.info(
                    "source.test_chat_scope status=%s",
                    "available" if found else "not_found",
                )
                self._test_chat_session_found = found

        for session in sessions:
            chat_id = str(session.get("username") or "")
            if not chat_id or chat_id.startswith(_IGNORED_PREFIXES):
                continue
            if self._test_chat_id and chat_id != self._test_chat_id:
                continue
            if access_policy is not None and not access_policy.allows(chat_id):
                continue
            if access_policy is None and self._whitelist and chat_id not in self._whitelist:
                continue

            cursor = self._cursors.get(chat_id)
            rows = self._read_messages(chat_id)
            chat_name = str(session.get("nick_name") or session.get("remark") or chat_id)
            is_group = chat_id.endswith("@chatroom")
            emitted_for_test_chat = 0

            newest = cursor or 0
            for row in rows:
                local_id = int(row.get("local_id") or 0)
                create_time = int(row.get("create_time") or 0)
                newest = max(newest, local_id)

                if cursor is not None and local_id <= cursor:
                    continue
                # 首次见到这个会话（还没有游标）才用回看窗口挡历史。原先靠一个全局
                # ``_primed`` 标志，只要第一轮 poll 读了会话却读不到消息（微信刚启动
                # 时解库会失败一两轮），标志就已置位，第二轮会把每个会话最近 25 条
                # 历史整段当成新消息报上去——实测 50 分钟前的消息全被重放。
                if cursor is None and create_time and create_time < self._startup_cutoff:
                    continue
                if str(row.get("type") or "") in _SYSTEM_TYPES:
                    continue

                out.append(
                    self._to_raw(row, chat_id=chat_id, chat_name=chat_name, is_group=is_group)
                )
                if chat_id == self._test_chat_id:
                    emitted_for_test_chat += 1

            if newest:
                self._cursors[chat_id] = newest
            if chat_id == self._test_chat_id:
                self._test_chat_poll_count += 1
                if self._test_chat_poll_count == 1 or self._test_chat_poll_count % 15 == 0:
                    LOGGER.info(
                        "source.test_chat_poll polls=%d rows=%d emitted=%d",
                        self._test_chat_poll_count,
                        len(rows),
                        emitted_for_test_chat,
                    )

        return sorted(out, key=lambda message: (message.create_time, message.local_id))

    def close(self) -> None:
        if self._policy_refresher is not None:
            self._policy_refresher.close()

    # ------------------------------------------------------------------ 内部
    def _read_messages(self, chat_id: str) -> list[dict[str, Any]]:
        try:
            rows: Any = self._db.get_messages(chat_id, limit=self._message_limit)
        except Exception as exc:
            if chat_id == self._test_chat_id:
                LOGGER.error(
                    "source.test_chat_read_failed error_type=%s",
                    type(exc).__name__,
                )
            else:
                LOGGER.debug("读取会话 %s 失败：%s", chat_id, exc)
            return []
        return [row for row in rows if isinstance(row, dict)]

    def _to_raw(
        self, row: dict[str, Any], *, chat_id: str, chat_name: str, is_group: bool
    ) -> RawMessage:
        sender_id = str(row.get("sender_username") or "")
        content = _strip_group_sender_prefix(str(row.get("content") or ""), sender_id)
        mentions = _mentioned_users(row.get("source")) if is_group else ()
        return RawMessage(
            chat_id=chat_id,
            chat_name=chat_name,
            is_group=is_group,
            sender_id=sender_id,
            sender_name=str(row.get("nick_name") or ""),
            local_id=int(row.get("local_id") or 0),
            create_time=int(row.get("create_time") or 0),
            text=content,
            msg_type=str(row.get("type") or "text"),
            mentions_me=(
                sender_id != self._self_wxid and self._self_wxid in mentions
                if mentions
                else self._mentions_self(content, sender_id)
            ),
            mentioned_user_ids=mentions,
            quotes_me=bool(self._self_wxid) and self._self_wxid in content,
            raw_content=content,
            source_shard=str(row.get("shard") or ""),
        )

    def _self_display_names(self) -> tuple[str, ...]:
        """本账号在 @ 列表里可能出现的名字。

        微信的 `@` 在正文里渲染成 **昵称**（``@我真的不是肥鱼``）而不是 wxid，
        只比 wxid 永远命中不了。群昵称与备注都算上以覆盖改名过的情况。
        """
        if self._self_names is not None:
            return self._self_names
        names: list[str] = []
        try:
            info = self._db.get_self_info() or {}
        except Exception as exc:
            LOGGER.debug("读取自身信息失败：%s", exc)
            info = {}
        for key in ("nick_name", "remark"):
            value = str(info.get(key) or "").strip()
            if value and value not in names:
                names.append(value)
        self._self_names = tuple(names)
        return self._self_names

    def _mentions_self(self, content: str, sender_id: str) -> bool:
        if not self._self_wxid or sender_id == self._self_wxid:
            return False
        if f"@{self._self_wxid}" in content:
            return True
        for name in self._self_display_names():
            # 微信在 @ 名字后面插 U+2005 窄空格，用它或空白/结尾做边界，
            # 否则「@肥鱼干」会误判成 @ 了「肥鱼」。
            if re.search(rf"@{re.escape(name)}(?=\s|\u2005|$)", content):
                return True
        return False
