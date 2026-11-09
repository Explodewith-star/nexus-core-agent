"""appmsg（type 49）解析。

结构来自对 wechatauto 实现的推导，不是猜测：

```text
引用回复   <appmsg><type>57</type><title>回复正文</title>
             <refermsg><content>被引用文本</content>
                       <chatusr>wxid</chatusr>
                       <displayname>名字</displayname></refermsg>
             <fromusername>wxid</fromusername></appmsg>

拍一拍     <appmsg><type>62</type><title>"A" 拍了拍 "B"</title>
             <patinfo><fromusername>wxid</fromusername>
                      <pattedusername>wxid或名字</pattedusername></patinfo></appmsg>
```

与 demo 实现的差异（有意为之）：

* **优先用 ElementTree 严格解析**，而不是字符串切分——后者遇到 CDATA、
  属性、嵌套同名标签时容易切错；
* 严格解析失败才回退到正则，因为微信的 XML 偶尔会有未转义的 ``&``；
* 两条路径都有测试覆盖，回退路径**不会因为没人走而烂掉**。

**已知局限**：所有 fixture 都是按推导结构合成的。真实样本到手后需要补 fixture
校准，但解析器设计不需要改。
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from enum import IntEnum
from typing import cast
from xml.etree.ElementTree import Element, ParseError

from defusedxml.ElementTree import fromstring as safe_fromstring

_APPMSG_START = "<appmsg"
_TYPE_TAG = re.compile(r"<type>\s*(\d+)\s*</type>")
_GROUP_PREFIX = re.compile(r"^[A-Za-z0-9_\-]{4,}:\n")
#: 表情引用的**非 XML** 形态：``wxid_xxx:<毫秒时间戳>:<flag>:<md5>::<len>``。
_STICKER_REF = re.compile(
    r"^[A-Za-z0-9_\-@.]+:(\d{10,})\s*:\s*\d+\s*:\s*([0-9a-fA-F]{32})", re.IGNORECASE
)

#: 本地库 `type` 列的取值（引用/卡片类消息）。**实测真实值是中文
#: 「文件/链接/卡片」**，不是数字 `49`——按数字判断会让引用解析在真机上
#: 永远不触发，而且不报错（只是 quietly 变成普通文本）。
APPMSG_TYPES = frozenset({"文件/链接/卡片", "链接", "49", "appmsg"})


class AppMsgSubType(IntEnum):
    TEXT = 1
    IMAGE = 3
    LINK = 5
    FILE = 6
    MINI_PROGRAM = 33
    QUOTE = 57
    PAT = 62
    CHANNEL = 51
    TRANSFER = 2000
    RED_PACKET = 2001


@dataclass(frozen=True, kw_only=True)
class QuoteInfo:
    """引用回复的目标。

    ``msg_type`` / ``server_id`` 是**被引用那条消息**的身份，不是这条引用消息的：

    * ``msg_type`` 决定"引用的是图片还是语音"——只判断 ``content`` 是不是
      XML，只能得到"某段非文本"，模型看到的就是 ``[非文本]``，等于什么都没说；
    * ``server_id`` 是本地库反查的关键：拿到它才能找到被引用的那条消息、
      进而读取那张图/那条语音。refermsg 里**没有** local_id。

    实测 refermsg 结构（278 条引用样本）：``<type>1</type><svrid>…</svrid>
    <fromusr>…</fromusr><chatusr>…</chatusr><displayname>…</displayname>
    <content>…</content><createtime>…</createtime>``。
    """

    content: str
    sender_channel_user_id: str
    sender_display_name: str
    msg_type: int = 0
    server_id: str = ""
    create_time: int = 0

    @property
    def is_non_text(self) -> bool:
        """被引用的内容不是纯文字（XML 里的图/文件，或表情引用串）。"""
        return self.content.lstrip().startswith("<") or bool(self.sticker_md5)

    @property
    def sticker_reference(self) -> tuple[str, int]:
        """表情引用串里的 (md5, 秒级时间)。

        **动图引用不是 XML**：实测 ``:595`` / ``:599`` 的 refermsg content 是
        ``wxid_xxx:1794223851603:0:943ebaae…::0`` 这种拼接串，前缀不是 ``<``，
        于是 ``media_kind`` 判成"文字"，模型直接读到这一整串 base64 味的垃圾，
        图也没读出来。第二个字段是**毫秒**时间戳，第四个是表情 md5。
        """
        match = _STICKER_REF.match(self.content.strip())
        if match is None:
            return "", 0
        return match.group(2).lower(), int(match.group(1)) // 1000

    @property
    def sticker_md5(self) -> str:
        return self.sticker_reference[0]

    @property
    def media_kind(self) -> str:
        """被引用内容的类型标签；文本返回空串。

        微信 local_type：3 图片、34 语音、43 视频、47 动画表情、49 链接/文件。
        优先看 ``content`` 的 XML 根元素（``<img>``/``<voicemsg>``/``<videomsg>``/
        ``<emoji>``），因为它比 ``type`` 更不容易在版本升级时漂移。
        """
        if self.sticker_md5:
            return "表情"
        body = self.content.lstrip()
        if not body.startswith("<"):
            return ""
        lowered = body[:200].lower()
        if "<voicemsg" in lowered:
            return "语音"
        if "<videomsg" in lowered:
            return "视频"
        if "<emoji" in lowered:
            return "表情"
        if "<img" in lowered or "<opener" in lowered:
            return "图片"
        return {
            3: "图片",
            34: "语音",
            43: "视频",
            47: "表情",
            49: "链接或文件",
        }.get(self.msg_type, "内容")


@dataclass(frozen=True, kw_only=True)
class PatInfo:
    """拍一拍。"""

    from_channel_user_id: str
    patted_channel_user_id: str
    title: str


@dataclass(frozen=True, kw_only=True)
class ParsedAppMsg:
    subtype: AppMsgSubType | int
    title: str
    description: str = ""
    url: str = ""
    quote: QuoteInfo | None = None
    pat: PatInfo | None = None

    @property
    def is_quote(self) -> bool:
        return self.quote is not None

    @property
    def is_pat(self) -> bool:
        return self.pat is not None


def strip_group_prefix(content: str, sender_channel_user_id: str = "") -> str:
    """剥掉群消息的 ``wxid:\\n`` 前缀。

    优先按已知发送者 ID 精确剥离；未知时用宽松正则，避免把正文里的
    ``key: value`` 当成前缀。
    """
    if not content:
        return ""
    if sender_channel_user_id and content.startswith(sender_channel_user_id + ":"):
        return content[len(sender_channel_user_id) + 1 :].lstrip("\n")
    match = _GROUP_PREFIX.match(content)
    if match and "<" in content[match.end() : match.end() + 1]:
        return content[match.end() :]
    return content


def parse_appmsg(content: str, *, sender_channel_user_id: str = "") -> ParsedAppMsg | None:
    """解析 type 49 的内容。非 appmsg 返回 None。"""
    body = strip_group_prefix(content or "", sender_channel_user_id).lstrip()

    start = body.find(_APPMSG_START)
    if start < 0:
        return None
    body = body[start:]
    # 本地库里的 content 是整条 ``<msg><appmsg>…</appmsg></msg>``，从 ``<appmsg``
    # 起截会留下尾巴 ``</msg>``，ElementTree 报 "junk after document element"，
    # 于是**所有真实样本都落到正则回退分支**——而那条分支不填被引用消息的
    # ``type/svrid/createtime``，等于白解析。这里截到 ``</appmsg>`` 为止。
    end = body.rfind("</appmsg>")
    if end >= 0:
        body = body[: end + len("</appmsg>")]

    parsed = _parse_with_elementtree(body)
    if parsed is not None:
        return parsed
    return _parse_with_regex(body)


# ---------------------------------------------------------------------- 严格解析


def _parse_with_elementtree(body: str) -> ParsedAppMsg | None:
    root = _try_parse(body)
    if root is None:
        # 微信偶尔输出未转义 & 或截断的 XML；只重试一次，避免循环
        root = _try_parse(_escape_bare_ampersands(body))
    if root is None:
        return None

    subtype = _int_or_none(_text(root, "type"))
    if subtype is None:
        return None

    title = _text(root, "title")
    result: dict[str, object] = {
        "subtype": subtype,
        "title": _unescape(title),
        "description": _unescape(_text(root, "des")),
        "url": _unescape(_text(root, "url")),
    }

    refer = root.find("refermsg")
    if refer is not None:
        result["quote"] = QuoteInfo(
            content=_unescape(_text(refer, "content")),
            sender_channel_user_id=_text(refer, "chatusr"),
            sender_display_name=_unescape(_text(refer, "displayname")),
            msg_type=_int_or_none(_text(refer, "type")) or 0,
            server_id=_text(refer, "svrid").strip(),
            create_time=_int_or_none(_text(refer, "createtime")) or 0,
        )

    pat = root.find("patinfo")
    if pat is not None:
        result["pat"] = PatInfo(
            from_channel_user_id=_text(pat, "fromusername"),
            patted_channel_user_id=_text(pat, "pattedusername"),
            title=_unescape(title),
        )

    return ParsedAppMsg(**result)  # type: ignore[arg-type]


def _try_parse(body: str) -> Element | None:
    """用 defusedxml 解析（防御 XXE / billion laughs）。失败返回 None。"""
    try:
        return cast("Element | None", safe_fromstring(body))
    except (ParseError, ValueError):
        return None


def _text(node: Element, tag: str) -> str:
    child = node.find(tag)
    if child is None or child.text is None:
        return ""
    return child.text


def _escape_bare_ampersands(body: str) -> str:
    """把裸露的 ``&`` 转成 ``&amp;``，其余实体保持不变。"""
    return re.sub(r"&(?!(?:[a-zA-Z][a-zA-Z0-9]*|#\d+|#x[0-9a-fA-F]+);)", "&amp;", body)


def _int_or_none(text: str) -> int | None:
    try:
        return int(text.strip())
    except (TypeError, ValueError):
        return None


def _unescape(text: str) -> str:
    return html.unescape(text).strip()


# ---------------------------------------------------------------------- 回退解析


def _parse_with_regex(body: str) -> ParsedAppMsg | None:
    match = _TYPE_TAG.search(body)
    if match is None:
        return None
    subtype = int(match.group(1))

    title = _block(body, "title")
    result: dict[str, object] = {
        "subtype": subtype,
        "title": _unescape(title),
        "description": _unescape(_block(body, "des")),
        "url": _unescape(_block(body, "url")),
    }

    refer = _block(body, "refermsg")
    if refer:
        result["quote"] = QuoteInfo(
            content=_unescape(_block(refer, "content")),
            sender_channel_user_id=_block(refer, "chatusr"),
            sender_display_name=_unescape(_block(refer, "displayname")),
            # 回退分支也要填齐：漏了这几个字段，"引用的是哪种媒体"和
            # "去哪个时间目录找本地文件"就都无从判断。
            msg_type=_int_or_none(_block(refer, "type")) or 0,
            server_id=_block(refer, "svrid").strip(),
            create_time=_int_or_none(_block(refer, "createtime")) or 0,
        )

    pat = _block(body, "patinfo")
    if pat:
        result["pat"] = PatInfo(
            from_channel_user_id=_block(pat, "fromusername"),
            patted_channel_user_id=_block(pat, "pattedusername"),
            title=_unescape(title),
        )

    return ParsedAppMsg(**result)  # type: ignore[arg-type]


def _block(text: str, tag: str) -> str:
    open_tag = f"<{tag}>"
    close_tag = f"</{tag}>"
    if open_tag not in text or close_tag not in text:
        return ""
    return text.split(open_tag, 1)[1].split(close_tag, 1)[0]
