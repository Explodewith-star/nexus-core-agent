from __future__ import annotations

import pytest

from nexus.modules.conversation.infrastructure.recall import _plain_text
from nexus.shared.application.content import semantic_text


@pytest.mark.parametrize(
    "value",
    ["[图片]", "[表情] [视频]", "[图片读取失败]", "[位置]", "[通话]", "[红包]", "[系统消息]"],
)
def test_transport_markers_are_not_semantic_content(value: str) -> None:
    assert semantic_text(value) == ""
    assert _plain_text({"parts": [{"type": "text", "text": value}]}) == ""


def test_real_text_and_native_emoji_are_kept() -> None:
    assert semantic_text("[图片] 今晚吃火锅") == "今晚吃火锅"
    assert semantic_text("今天很开心 😊 [未知标记]") == "今天很开心 😊 [未知标记]"
    assert (
        _plain_text(
            {"parts": [{"type": "image", "media_ref": "x"}, {"type": "text", "text": "今晚吃火锅"}]}
        )
        == "今晚吃火锅"
    )
