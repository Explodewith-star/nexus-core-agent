from __future__ import annotations

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.mapper import message_key, to_canonical_event
from nexus_channel_wechat.messages import RawMessage

CONFIG = ChannelConfig(
    tenant_id="t1",
    workspace_id="w1",
    channel_instance_id="wx-1",
    self_wxid="wxid_bot",
    timezone="Asia/Shanghai",
)

# 2026-10-30 12:00:00 +08:00
EPOCH = 1793332800


def raw(**overrides: object) -> RawMessage:
    base: dict[str, object] = {
        "chat_id": "c-group-1",
        "chat_name": "技术交流群",
        "is_group": True,
        "sender_id": "wxid_abc",
        "sender_name": "小明",
        "local_id": 1001,
        "create_time": EPOCH,
        "text": "@大肥鱼 今天服务器又挂了",
    }
    base.update(overrides)
    return RawMessage(**base)  # type: ignore[arg-type]


def test_event_is_deterministic() -> None:
    first = to_canonical_event(raw(), config=CONFIG)
    second = to_canonical_event(raw(), config=CONFIG)

    assert first == second
    assert first["event_id"] == first["idempotency_key"]
    assert first["event_id"] == message_key(CONFIG, raw())


def test_required_contract_fields_present() -> None:
    event = to_canonical_event(raw(), config=CONFIG)

    for field in (
        "schema_version",
        "event_id",
        "event_type",
        "occurred_at",
        "scope",
        "channel",
        "conversation",
        "message",
        "sender",
        "content_parts",
        "idempotency_key",
    ):
        assert field in event, field


def test_group_and_direct_kinds() -> None:
    assert to_canonical_event(raw(), config=CONFIG)["conversation"]["kind"] == "group"
    direct = to_canonical_event(raw(chat_id="c-dm-1", is_group=False, text="在吗"), config=CONFIG)
    assert direct["conversation"]["kind"] == "direct"


def test_occurred_at_uses_configured_timezone() -> None:
    event = to_canonical_event(raw(), config=CONFIG)

    assert event["occurred_at"] == "2026-10-30T12:00:00+08:00"


def test_mention_is_recorded_when_addressed() -> None:
    event = to_canonical_event(raw(mentions_me=True), config=CONFIG)

    assert event["mentions"] == [{"kind": "user", "channel_user_id": "wxid_bot"}]


def test_no_mentions_field_when_not_addressed() -> None:
    assert "mentions" not in to_canonical_event(raw(), config=CONFIG)


def test_non_text_message_gets_placeholder() -> None:
    event = to_canonical_event(raw(text="", msg_type="图片"), config=CONFIG)

    assert event["content_parts"][0]["text"] == "[图片]"


def test_markup_body_of_known_type_becomes_placeholder() -> None:
    event = to_canonical_event(
        raw(text='<msg><emoji fromusername="wxid_abc" /></msg>', msg_type="动画表情"),
        config=CONFIG,
    )

    assert event["content_parts"][0]["text"] == "[表情]"


def test_angle_brackets_in_plain_text_are_kept() -> None:
    event = to_canonical_event(raw(text="<div> 标签怎么写", msg_type="文本"), config=CONFIG)

    assert event["content_parts"][0]["text"] == "<div> 标签怎么写"


def test_scope_omits_missing_workspace() -> None:
    config = ChannelConfig(tenant_id="t1", workspace_id=None)

    assert to_canonical_event(raw(), config=config)["scope"] == {"tenant_id": "t1"}


def test_sequence_uses_local_id() -> None:
    event = to_canonical_event(raw(local_id=42), config=CONFIG)

    assert event["message"]["channel_sequence"] == 42
    assert event["message"]["message_id"] == "c-group-1:42"
