"""一条消息的「正文」提取。

单独一个模块是为了让**接收**（落库时就学称呼）和**生成**（装配 Prompt）
用同一条规则。两处各写一遍的话，迟早出现"决策看到的是 A、记忆学的是 B"
这种只有真机才看得见的错位。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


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


__all__ = ["text_of"]
