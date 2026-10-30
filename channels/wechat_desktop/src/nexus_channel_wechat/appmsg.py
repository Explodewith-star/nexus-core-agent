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
    """引用回复的目标。"""

    content: str
    sender_channel_user_id: str
    sender_display_name: str

    @property
    def is_non_text(self) -> bool:
        """被引用的内容本身是 XML（图片/文件等）。"""
        return self.content.lstrip().startswith("<")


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
