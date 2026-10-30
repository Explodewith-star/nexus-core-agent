"""appmsg → CanonicalEvent 的端到端映射测试。

XML 结构按 wechatauto 实现推导；真实样本到手后在此追加。
"""

from __future__ import annotations

from typing import Any

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.mapper import to_canonical_event
from nexus_channel_wechat.messages import RawMessage

CONFIG = ChannelConfig(
    tenant_id="t1",
    workspace_id="w1",
    channel_instance_id="wx-1",
    self_wxid="wxid_bot",
    timezone="Asia/Shanghai",
)

EPOCH = 1793332800

QUOTE_XML = """<appmsg appid="" sdkver="0">
  <title>已经恢复了</title>
  <type>57</type>
  <refermsg>
    <type>1</type>
    <chatusr>wxid_bot</chatusr>
    <displayname>大肥鱼</displayname>
    <content>服务器又挂了</content>
  </refermsg>
</appmsg>"""

PAT_XML = """<appmsg appid="" sdkver="0">
  <title>"老张" 拍了拍我</title>
  <type>62</type>
  <patinfo>
    <fromusername>wxid_zhang</fromusername>
    <pattedusername>wxid_bot</pattedusername>
  </patinfo>
</appmsg>"""


def raw(**overrides: object) -> RawMessage:
    base: dict[str, object] = {
        "chat_id": "c-group-1",
        "chat_name": "技术交流群",
        "is_group": True,
        "sender_id": "wxid_abc",
        "sender_name": "小明",
        "local_id": 1003,
        "create_time": EPOCH,
        "text": "",
        "msg_type": "文件/链接/卡片",
    }
    base.update(overrides)
    return RawMessage(**base)  # type: ignore[arg-type]


def parts(event: dict[str, Any]) -> list[dict[str, Any]]:
    value: list[dict[str, Any]] = event["content_parts"]
    return value


# --------------------------------------------------------------------- 引用回复


def test_quote_becomes_quote_plus_text_parts() -> None:
    event = to_canonical_event(raw(raw_content=QUOTE_XML), config=CONFIG)

    assert [part["type"] for part in parts(event)] == ["quote", "text"]
    assert parts(event)[0]["quoted_text"] == "服务器又挂了"
    assert parts(event)[0]["quoted_sender_id"] == "wxid_bot"
    assert parts(event)[1]["text"] == "已经恢复了"


def test_quote_without_message_id_is_marked_in_ext() -> None:
    event = to_canonical_event(raw(raw_content=QUOTE_XML), config=CONFIG)

    assert event["ext"]["quoted_message_id_unavailable"] is True
    assert "quoted_message_id" not in parts(event)[0]


def test_quote_of_agent_sets_ext_flag() -> None:
    event = to_canonical_event(raw(raw_content=QUOTE_XML), config=CONFIG)

    assert event["ext"]["quotes_agent"] is True


def test_quote_of_someone_else_does_not_set_flag() -> None:
    other = QUOTE_XML.replace("wxid_bot", "wxid_someone_else")

    event = to_canonical_event(raw(raw_content=other), config=CONFIG)

    assert "quotes_agent" not in event.get("ext", {})


def test_group_prefix_is_stripped_before_parsing() -> None:
    prefixed = "wxid_abc:\n" + QUOTE_XML

    event = to_canonical_event(raw(raw_content=prefixed), config=CONFIG)

    assert parts(event)[0]["type"] == "quote"


# --------------------------------------------------------------------- 拍一拍


def test_pat_becomes_system_plus_text() -> None:
    event = to_canonical_event(raw(raw_content=PAT_XML), config=CONFIG)

    assert [part["type"] for part in parts(event)] == ["system", "text"]
    assert parts(event)[0]["event"] == "message.patted"
    assert parts(event)[1]["text"] == "有人拍了拍你"


def test_pat_of_someone_else_keeps_title() -> None:
    other = PAT_XML.replace("wxid_bot", "wxid_other")

    event = to_canonical_event(raw(raw_content=other), config=CONFIG)

    assert parts(event)[1]["text"] != "有人拍了拍你"


# --------------------------------------------------------------------- 其他类型


def test_non_appmsg_type_falls_back_to_placeholder() -> None:
    event = to_canonical_event(raw(msg_type="图片", raw_content=""), config=CONFIG)

    assert parts(event) == [{"type": "text", "text": "[图片]"}]


def test_appmsg_link_keeps_placeholder_text() -> None:
    link = "<appmsg><type>5</type><title>文章</title><url>https://x</url></appmsg>"

    event = to_canonical_event(raw(raw_content=link), config=CONFIG)

    assert parts(event) == [{"type": "text", "text": "[链接]"}]


def test_plain_text_message_unchanged() -> None:
    event = to_canonical_event(
        raw(msg_type="文本", text="普通消息", raw_content="普通消息"), config=CONFIG
    )

    assert parts(event) == [{"type": "text", "text": "普通消息"}]


# --------------------------------------------------------------------- 契约兼容


def _schema_validator() -> Any:
    """直接按仓库根目录的 JSON Schema 校验，不依赖 nexus 主包。"""
    import json
    from pathlib import Path

    from jsonschema import Draft202012Validator

    root = Path(__file__).resolve().parents[3]
    schema = json.loads(
        (root / "contracts" / "canonical-event.schema.json").read_text(encoding="utf-8")
    )
    return Draft202012Validator(schema)


def test_quote_event_passes_contract_validation() -> None:
    event = to_canonical_event(raw(raw_content=QUOTE_XML), config=CONFIG)

    _schema_validator().validate(event)
    assert event["idempotency_key"] == "wx-1:c-group-1:1003"


def test_pat_event_passes_contract_validation() -> None:
    event = to_canonical_event(raw(raw_content=PAT_XML), config=CONFIG)

    _schema_validator().validate(event)


def test_text_event_passes_contract_validation() -> None:
    event = to_canonical_event(
        raw(msg_type="文本", text="普通消息", raw_content="普通消息"), config=CONFIG
    )

    _schema_validator().validate(event)
