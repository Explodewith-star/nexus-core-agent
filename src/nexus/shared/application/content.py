"""Text available for semantic extraction, excluding transport placeholders."""

from __future__ import annotations

import re

_MEDIA_PLACEHOLDERS = re.compile(
    r"\[(?:图片|表情|链接|视频|语音|文件|位置|系统消息|通话|红包|图片读取失败)\]"
)


def semantic_text(text: str) -> str:
    return _MEDIA_PLACEHOLDERS.sub(" ", text).strip()
