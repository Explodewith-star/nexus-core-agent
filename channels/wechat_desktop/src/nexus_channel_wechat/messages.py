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


class MessageSource(Protocol):
    """消息来源。实现可以是真实微信库，也可以是 fixture。"""

    def poll(self) -> list[RawMessage]:
        """返回自上次调用以来的新消息（按时间升序）。"""
        ...

    def describe(self) -> str:
        """人类可读的来源描述，用于启动日志。"""
        ...
