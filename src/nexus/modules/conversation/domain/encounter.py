"""接触时间线（C1）。

**这个文件只做两件事**：描述"她和某個人见过面"这一事实的形状，以及从一句话里
判断这次见面是"他自报家门"还是"被别人介绍"。两件都是纯函数/值对象，
不读时钟、不查库——跨会话回忆必须可重放，否则灰度对比和故障回放都做不了。

为什么需要 `intro_kind`：用户问的是「是怎么认识的」。同一句"我是做开发的"和
"这是蛋哥，我朋友"是两种完全不同的相识方式，后者能答"谁介绍的"，前者只能答
"他自己说的"。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError


class IntroKind(StrEnum):
    """这次见面是怎么发生的。"""

    SELF_INTRO = "self_intro"
    """他自己介绍自己（"我是做开发的"、"叫我老张"）。"""
    INTRODUCED_BY = "introduced_by"
    """被别人介绍（"这是蛋哥"、"他叫洋哥"）。"""
    APPEARED = "appeared"
    """就是出现了，没有任何介绍。最常见，也是默认值。"""


_SELF_INTRO = re.compile(r"(?:^|[，。！？\s])(?:我(?:叫|是|姓)|叫我)")
_INTRODUCED = re.compile(r"这是|他叫|她叫|介绍一下|我(?:朋友|同事|同学|哥们)")


def intro_kind_of(text: str | None) -> IntroKind:
    """从第一次见面那句话里判断相识方式。

    顺序**不能反**：一句话里同时出现"我朋友"和"我叫"时，先说出口的是介绍别人，
    所以 ``introduced_by`` 优先。误判的代价只是少一句"谁介绍的"，不会编事实。
    """
    body = (text or "").strip()
    if not body:
        return IntroKind.APPEARED
    if _INTRODUCED.search(body):
        return IntroKind.INTRODUCED_BY
    if _SELF_INTRO.search(body):
        return IntroKind.SELF_INTRO
    return IntroKind.APPEARED


@dataclass(frozen=True, kw_only=True)
class Encounter(ValueObject):
    """她与某人在某个会话里的一次（可重复的）接触。"""

    tenant_id: str
    channel_instance_id: str
    subject_channel_user_id: str
    conversation_id: str
    first_seen_at: datetime
    last_seen_at: datetime
    message_count: int
    first_message_id: str
    first_quote: str = ""
    intro_kind: IntroKind = IntroKind.APPEARED
    #: 渲染用：会话的人话名字与类型（群聊/私聊）。由查询时 join 得到，不落库。
    conversation_name: str = ""
    conversation_kind: str = "group"
    #: 渲染用：这个人的显示名。查不到就空着，由渲染层退回 wxid。
    subject_display_name: str = ""

    def __post_init__(self) -> None:
        if not self.subject_channel_user_id or not self.conversation_id:
            raise InvalidValueError("接触记录缺少主体或会话")
        if self.first_seen_at.tzinfo is None or self.last_seen_at.tzinfo is None:
            raise InvalidValueError("接触记录的时间必须带时区")
        if self.last_seen_at < self.first_seen_at:
            raise InvalidValueError("接触记录的 last_seen_at 早于 first_seen_at")
        if self.message_count <= 0:
            raise InvalidValueError("接触记录的消息数必须为正", count=self.message_count)

    def where(self) -> str:
        """ "在哪里"的人话表述。"""
        if self.conversation_kind == "direct":
            return "私聊"
        return self.conversation_name or "一个群"
