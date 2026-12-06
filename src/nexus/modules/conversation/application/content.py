"""一条消息的「正文」提取。

单独一个模块是为了让**接收**（落库时就学称呼）和**生成**（装配 Prompt）
用同一条规则。两处各写一遍的话，迟早出现"决策看到的是 A、记忆学的是 B"
这种只有真机才看得见的错位。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from nexus.contracts.canonical_event import ChannelType
from nexus.modules.conversation.domain.value_objects import ConversationKind
from nexus.modules.conversation.domain.voice_policy import is_speakable, requested_modality

VOICE_REQUEST_QUIET_SECONDS = 1.5
VOICE_REQUEST_PRIORITY = 10


def text_of(content: Mapping[str, Any]) -> str | None:
    """把 ``text`` 段落拼回正文。

    只取 text 段：``quote`` 段是被引用的**别人的话**，混进正文会让模型
    把引用内容当成本次提问；``system`` 段（拍一拍等）同理。
    图片的 ``caption`` 是通道写的说明（"这是对方刚刚引用的一条图片"），
    那不是对方说的话，也不该拿去做称呼识别。
    """
    parts = content.get("parts")
    if not isinstance(parts, list):
        return None
    texts = [
        part["text"]
        for part in parts
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
    ]
    joined = "\n".join(text for text in texts if text.strip()).strip()
    return joined or None


def message_voice_modality(
    body: str | None,
    *,
    channel_type: str,
    is_direct: bool,
    mentioned: bool = False,
    agent_display_name: str = "",
) -> str:
    return requested_modality(
        body,
        wechat_mention=not is_direct and mentioned,
        direct_address=agent_display_name
        if is_direct and channel_type == ChannelType.wechat_desktop.value
        else "",
    )


def is_short_voice_request(
    content: Mapping[str, Any],
    *,
    channel_type: str,
    kind: ConversationKind,
    agent_id: str,
    agent_display_name: str = "",
) -> bool:
    """A standalone WeChat text request for a short spoken reply."""
    if channel_type != ChannelType.wechat_desktop.value or kind not in (
        ConversationKind.DIRECT,
        ConversationKind.GROUP,
    ):
        return False
    parts = content.get("parts")
    if (
        not isinstance(parts, list)
        or len(parts) != 1
        or not isinstance(parts[0], Mapping)
        or parts[0].get("type") != "text"
    ):
        return False
    if kind is ConversationKind.GROUP:
        mentions = content.get("mentions")
        if (
            not agent_id
            or not isinstance(mentions, list)
            or len(mentions) != 1
            or not isinstance(mentions[0], Mapping)
            or mentions[0].get("channel_user_id") != agent_id
        ):
            return False
    body = text_of(content) or ""
    return (
        len(body) <= 80
        and is_speakable(body)
        and message_voice_modality(
            body,
            channel_type=channel_type,
            is_direct=kind is ConversationKind.DIRECT,
            mentioned=kind is ConversationKind.GROUP,
            agent_display_name=agent_display_name,
        )
        == "voice"
    )


__all__ = [
    "VOICE_REQUEST_PRIORITY",
    "VOICE_REQUEST_QUIET_SECONDS",
    "is_short_voice_request",
    "message_voice_modality",
    "text_of",
]
