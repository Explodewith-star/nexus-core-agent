"""通道内部的原始消息模型与数据源接口。

这些结构是**通道私有**的，不进入平台核心；经过 ``mapper`` 转换后才成为
CanonicalEvent。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, kw_only=True)
class RawMessage:
    """从微信侧读到的原始消息。字段刻意保持宽泛，映射交给 mapper。"""

    chat_id: str
    chat_name: str
    is_group: bool
    sender_id: str
    sender_name: str
    local_id: int
    create_time: int
    text: str = ""
    msg_type: str = "text"
    mentions_me: bool = False
    mentioned_user_ids: tuple[str, ...] = ()
    quotes_me: bool = False
    raw_content: str = ""
    """原始内容（可能是 appmsg XML）。用于解析引用回复与拍一拍。"""
    source_shard: str = ""
    quoted_md5: str = ""
    """被引用内容里那个 32 位 md5（表情/图片都有）。

    refermsg 的 ``<content>`` 是转义后的消息 XML，里面直接带 ``md5="…"``——
    所以**不需要**用 ``svrid`` 反查就能定位本地文件。实测两条引用表情的样本
    （``:590``/``:593``）都满足这一点。
    """
    quoted_kind: str = ""
    """被引用内容的类型标签：表情 / 图片 / 语音 / 视频 / 链接或文件。"""
    quoted_create_time: int = 0
    quoted_server_id: str = ""
    """被引用消息的 ``svrid``（= 本地库的 ``server_id``）。

    表情/图片的引用还能拿到 md5，**图片的文件名却不是这个 md5**——实测同会话
    400 行正文 md5 与 ``Img/`` 目录 0 命中。所以图片只能靠 svrid 反查本地行；
    语音消息"回复某条消息"时更是只有 svrid（``<extcommoninfo><refermsg>``）。
    """


class MessageSource(Protocol):
    """消息来源。实现可以是真实微信库，也可以是 fixture。"""

    def poll(self) -> list[RawMessage]:
        """返回自上次调用以来的新消息（按时间升序）。"""
        ...

    def describe(self) -> str:
        """人类可读的来源描述，用于启动日志。"""
        ...
