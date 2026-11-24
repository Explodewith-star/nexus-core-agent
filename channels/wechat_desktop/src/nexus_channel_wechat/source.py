"""消息来源实现。

* ``FixtureSource``：从 JSON 文件读取，用于无微信环境下的联调与测试；
* ``WechatDbSource``：包装 ``wechatauto.WeChatDB`` 的只读库访问。

``wechatauto`` **不随本仓库分发**，通过 ``NEXUS_CHANNEL_WECHATAUTO_PATH``
指向本地副本（见 README）。缺失时不要静默降级，直接报错。
"""

from __future__ import annotations

import contextlib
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

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring

from nexus_channel_wechat.appmsg import APPMSG_TYPES, parse_appmsg
from nexus_channel_wechat.contact_lookup import ContactMatch, exact_contact_matches
from nexus_channel_wechat.media_keys import MediaKeyError
from nexus_channel_wechat.message_payload import decode_bounded_text, strip_group_sender_prefix
from nexus_channel_wechat.messages import RawMessage
from nexus_channel_wechat.policy import PolicyRefresher

LOGGER = logging.getLogger("nexus.channel.wechat.source")

#: 公众号/系统账号前缀，通道层直接忽略
_IGNORED_PREFIXES = ("gh_", "weixin", "fmessage", "medianote", "floatbottle")

#: 系统事件（撤回通知、群公告变更等）。它们没有真实发言人，正文是
#: ``<sysmsg>`` XML，当成用户消息上报会在历史里插进一个 ``unknown`` 发言人。
_SYSTEM_TYPES = frozenset({"系统消息"})
_SOURCE_LIMIT = 64 * 1024


def _quoted_media(content: str, msg_type: str) -> tuple[str, str, int, str]:
    """引用消息里被引用内容的 (md5, 类型, 时间, svrid)。

    refermsg 的 ``<content>`` 是**转义后的消息 XML**，里面直接带 ``md5="…"``：

    * 引用表情：``<msg><emoji md5="66047f74…"/></msg>``
    * 引用图片：``<msg><img md5="…"/></msg>``

    所以表情不需要用 ``svrid`` 去反查本地库——这条路径更短。**图片不行**：
    实测图片文件名不是这个 md5（同会话 400 行正文 md5 与 `Img/` 目录 0 命中），
    只能靠 ``svrid`` 找本地行，所以 svrid 也要一起带出去。

    语音消息"回复某条消息"时，引用信息在 ``<extcommoninfo><refermsg>`` 里，
    **只有 svrid 和 createtime**（没有 chatusr/content）——那种情况把类型留空，
    由读取侧按 svrid 反查后再判断。
    """
    if msg_type in APPMSG_TYPES:
        try:
            parsed = parse_appmsg(content)
        except Exception:
            return "", "", 0, ""
        quote = parsed.quote if parsed is not None else None
        if quote is not None:
            sticker_md5, sticker_time = quote.sticker_reference
            if sticker_md5:
                # 动图引用不是 XML（`wxid:毫秒:flag:md5::len`），只能从串里取。
                return sticker_md5, "表情", sticker_time, quote.server_id
            kind = quote.media_kind
            if not kind:
                return "", "", 0, ""
            matches = _MD5_IN_QUOTE.findall(quote.content)
            # 同一个 md5 会在 emoji 标签里重复四五次（androidmd5/s60v3md5…），去重后取第一个。
            md5 = matches[0].lower() if matches else ""
            return md5, kind, quote.create_time, quote.server_id
    if msg_type in _SELF_QUOTE_TYPES:
        created, server_id = _extcommoninfo_quote(content)
        return "", "", created, server_id
    return "", "", 0, ""


def _extcommoninfo_quote(content: str) -> tuple[int, str]:
    """``<extcommoninfo><refermsg>`` 里的 (createtime, svrid)。取不到就返回空。"""
    if not content or "refermsg" not in content:
        return 0, ""
    try:
        root = fromstring(content)
    except (ValueError, UnicodeError, ParseError, DefusedXmlException):
        return 0, ""
    server_id = (root.findtext(".//refermsg/svrid") or "").strip()
    created = (root.findtext(".//refermsg/createtime") or "").strip()
    if not server_id.isdigit():
        return 0, ""
    return (int(created) if created.isdigit() else 0), server_id


_MD5_IN_QUOTE = re.compile(r'md5\s*=\s*"([0-9a-fA-F]{32})"')
#: "回复某条消息"时，引用信息藏在 ``extcommoninfo`` 里的消息类型。
_SELF_QUOTE_TYPES = frozenset({"语音"})
#: 反查被引用语音时扫描的本地行数上限。
_QUOTED_ROW_SCAN = 500


def _mentioned_users(source: object) -> tuple[str, ...]:
    if not source:
        return ()
    try:
        source = decode_bounded_text(source, max_bytes=_SOURCE_LIMIT)
        root = fromstring(source)
        users = root.findtext(".//atuserlist") or ""
        return tuple(dict.fromkeys(user.strip() for user in users.split(",") if user.strip()))
    except (ValueError, UnicodeError, ParseError, DefusedXmlException) as exc:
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
        image_reader: Callable[[Any, RawMessage], tuple[bytes, ...]] | None = None,
        sticker_reader: Callable[[Any, RawMessage], tuple[bytes, ...]] | None = None,
        video_reader: Callable[[Any, RawMessage], tuple[bytes, ...]] | None = None,
        voice_reader: Callable[[Any, RawMessage], str] | None = None,
        quoted_reader: Callable[..., tuple[bytes, ...]] | None = None,
        quoted_image_reader: Callable[..., tuple[bytes, ...]] | None = None,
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
        # 会话显示名兜底解析（session 表里常缺群名）+ 缓存：否则每个 poll
        # 都要为每个会话打开一次 contact.db。
        self._chat_names: dict[str, str] = {}
        # 发言人显示名缓存（按 wxid）。消息行里**没有**昵称，只能按人查一次
        # contact.db；同一个人在群里说一百句也只该查一次。
        self._sender_names: dict[str, str] = {}
        self._image_reader = image_reader
        self._sticker_reader = sticker_reader
        self._video_reader = video_reader
        self._voice_reader = voice_reader
        self._quoted_reader = quoted_reader
        self._quoted_image_reader = quoted_image_reader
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

    def read_local_image(self, raw: RawMessage) -> tuple[bytes, ...]:
        if not raw.source_shard:
            raise ValueError("image_shard_missing")
        if not re.fullmatch(r"[A-Za-z0-9_.@-]+", raw.chat_id):
            raise ValueError("image_chat_invalid")
        if self._image_reader is None:
            raise MediaKeyError("media_keys_unconfigured")
        return self._image_reader(self._db, raw)

    def read_local_sticker(self, raw: RawMessage) -> tuple[bytes, ...]:
        if not raw.source_shard:
            raise ValueError("sticker_shard_missing")
        if not re.fullmatch(r"[A-Za-z0-9_.@-]+", raw.chat_id):
            raise ValueError("sticker_chat_invalid")
        if self._sticker_reader is None:
            raise MediaKeyError("sticker_reader_unconfigured")
        return self._sticker_reader(self._db, raw)

    def read_local_video(self, raw: RawMessage) -> tuple[bytes, ...]:
        """视频封面帧。**不需要媒体密钥**：封面是明文 jpg。"""
        if not raw.source_shard:
            raise ValueError("image_shard_missing")
        if not re.fullmatch(r"[A-Za-z0-9_.@-]+", raw.chat_id):
            raise ValueError("image_chat_invalid")
        if self._video_reader is None:
            raise MediaKeyError("video_reader_unconfigured")
        return self._video_reader(self._db, raw)

    def read_local_voice(self, raw: RawMessage) -> str:
        """语音转写。**不需要媒体密钥**，但需要 Node 解 SILK。失败返回空串。"""
        if not raw.source_shard or not re.fullmatch(r"[A-Za-z0-9_.@-]+", raw.chat_id):
            return ""
        if self._voice_reader is None:
            return ""
        return self._voice_reader(self._db, raw)

    def read_quoted_media(self, raw: RawMessage) -> tuple[bytes, ...]:
        """被引用/被回复的那张表情或图片。

        表情按 ``md5`` 直接定位（refermsg 里就带着）；图片只能按 ``svrid``
        反查本地行——正文里的 md5 **不是**文件名。
        """
        if not re.fullmatch(r"[A-Za-z0-9_.@-]+", raw.chat_id):
            raise ValueError("quoted_chat_invalid")
        if raw.quoted_kind and raw.quoted_kind not in ("表情", "图片"):
            return ()
        # 图片**不能**按 md5 走：那个 md5 不是文件名。其余有 md5 的（表情）走 md5。
        if raw.quoted_kind != "图片" and raw.quoted_md5:
            if self._quoted_reader is None or not raw.source_shard:
                return ()
            return self._quoted_reader(
                self._db,
                raw.quoted_md5,
                chat_id=raw.chat_id,
                create_time=raw.quoted_create_time or raw.create_time,
            )
        if raw.quoted_server_id and self._quoted_image_reader is not None:
            return self._quoted_image_reader(
                self._db,
                raw.quoted_server_id,
                chat_id=raw.chat_id,
                create_time=raw.quoted_create_time or raw.create_time,
            )
        return ()

    def read_favorite_sticker(self, md5: str) -> tuple[bytes, ...]:
        """按 md5 读**收藏**表情（构建表情目录用，不依赖具体消息行）。"""
        if self._quoted_reader is None or not md5:
            return ()
        return self._quoted_reader(self._db, md5, chat_id="", create_time=0)

    def read_quoted_voice(self, raw: RawMessage) -> str:
        """被引用的那条语音的转写文本。

        只有 ``svrid``，所以先用窄查询找到本地 ``local_id``，再走普通语音转写。
        任何一步找不到都返回空串——占位符还在，不会更糟。
        """
        if self._voice_reader is None or not raw.quoted_server_id:
            return ""
        if not re.fullmatch(r"[A-Za-z0-9_.@-]+", raw.chat_id):
            return ""
        try:
            rows = [
                row
                for row in self._db.get_voice_rows(raw.chat_id, limit=_QUOTED_ROW_SCAN)
                if str(row.get("server_id") or "") == raw.quoted_server_id
            ]
        except Exception as exc:
            LOGGER.warning("quoted.voice_lookup_failed error_type=%s", type(exc).__name__)
            return ""
        if len(rows) != 1:
            return ""
        target = rows[0]
        local_id = int(target.get("local_id") or 0)
        if not local_id:
            return ""
        row = self._db.get_message_row(
            raw.chat_id, local_id, local_type=34, shard=target.get("shard") or None
        )
        if not row:
            return ""
        proxy = RawMessage(
            chat_id=raw.chat_id,
            chat_name=raw.chat_name,
            is_group=raw.is_group,
            sender_id=str(row.get("sender_username") or ""),
            sender_name="",
            local_id=local_id,
            create_time=int(row.get("create_time") or 0),
            msg_type="语音",
            source_shard=str(row.get("shard") or ""),
        )
        return self._voice_reader(self._db, proxy)

    def allowed_chats(self) -> frozenset[str]:
        """当前**实际生效**的准入名单（启动时 env ∪ 平台下发的实时策略）。

        图片/语音识别要用它，而不是 ``config.whitelist``：后者只在启动时读一次，
        管理员在平台上"加入白名单"之后，采集立刻生效、识别却一直是旧名单——
        2026-11-24 实测 11 次「未获准进行图片识别」全出在这个缝里。
        """
        names = set(self._whitelist)
        if self._policy_refresher is not None:
            with contextlib.suppress(Exception):
                names |= set(self._policy_refresher.current_policy().allow)
        return frozenset(names)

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
            chat_name = self._chat_name(session, chat_id)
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
    def _chat_name(self, session: dict[str, Any], chat_id: str) -> str:
        """会话显示名：session 表 → contact 表兜底 → 退回 chat_id。

        **为什么需要兜底**：群聊的 ``nick_name`` 在 session 表里经常是空的，
        于是事件里的 ``conversation.title`` 一直是 ``xxx@chatroom``，
        平台侧就永远拿不到群名——而"在哪里认识的"这类回忆完全依赖它。
        """
        cached = self._chat_names.get(chat_id)
        if cached:
            return cached
        name = str(session.get("nick_name") or session.get("remark") or "").strip()
        if not name:
            getter = getattr(self._db, "get_nickname", None)
            if callable(getter):
                try:
                    name = str(getter(chat_id) or "").strip()
                except Exception as exc:  # 渠道库读不到只是没有名字，不该影响采集
                    LOGGER.debug("读取会话名失败 %s: %s", chat_id, exc)
                    name = ""
        if not name or name == chat_id:
            return chat_id
        self._chat_names[chat_id] = name
        return name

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

    def _sender_name(self, sender_id: str) -> str:
        """发言人的显示名：按 wxid **精确查一行** contact.db，结果按人缓存。

        **为什么需要**：``get_messages`` 返回的行里没有昵称（只有数字 sender_id，
        经 Name2Id 解析成 wxid），所以事件里的 ``sender.display_name`` 一直是
        null——平台侧 28 个身份、``display_name`` 全是 NULL，模型只能看到
        「成员1/成员2」。真机症状：介绍过的人隔天就不认识了。

        **为什么按人点查而不是枚举群成员**：枚举群成员在反风控清单上；
        而"这个人叫什么"只需要 ``WHERE username=?`` 一行，不点界面、不遍历。
        查不到（陌生人还没进通讯录）就留空，下次再试。
        """
        if not sender_id or sender_id == "unknown":
            return ""
        cached = self._sender_names.get(sender_id)
        if cached:
            return cached
        getter = getattr(self._db, "get_nickname", None)
        if not callable(getter):
            return ""
        try:
            name = str(getter(sender_id) or "").strip()
        except Exception as exc:  # 读本地库失败只是没有名字，不该影响采集
            LOGGER.debug("读取发言人昵称失败 %s: %s", sender_id, exc)
            return ""
        # vendor 的 get_nickname 查不到时会原样返回传进去的 wxid，那不是名字。
        if not name or name == sender_id:
            return ""
        self._sender_names[sender_id] = name
        return name

    def _to_raw(
        self, row: dict[str, Any], *, chat_id: str, chat_name: str, is_group: bool
    ) -> RawMessage:
        sender_id = str(row.get("sender_username") or "")
        content = strip_group_sender_prefix(str(row.get("content") or ""), sender_id)
        mentions = _mentioned_users(row.get("source")) if is_group else ()
        msg_type = str(row.get("type") or "text")
        quoted_md5, quoted_kind, quoted_time, quoted_server_id = _quoted_media(content, msg_type)
        return RawMessage(
            chat_id=chat_id,
            chat_name=chat_name,
            is_group=is_group,
            sender_id=sender_id,
            sender_name=str(row.get("nick_name") or "") or self._sender_name(sender_id),
            local_id=int(row.get("local_id") or 0),
            create_time=int(row.get("create_time") or 0),
            text=content,
            msg_type=msg_type,
            mentions_me=(
                sender_id != self._self_wxid and self._self_wxid in mentions
                if mentions
                else self._mentions_self(content, sender_id)
            ),
            mentioned_user_ids=mentions,
            quotes_me=bool(self._self_wxid) and self._self_wxid in content,
            raw_content=content,
            source_shard=str(row.get("shard") or ""),
            quoted_md5=quoted_md5,
            quoted_kind=quoted_kind,
            quoted_create_time=quoted_time,
            quoted_server_id=quoted_server_id,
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
