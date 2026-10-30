from __future__ import annotations

import time
from typing import Any

from nexus_channel_wechat.source import WechatDbSource


class FakeDb:
    def __init__(
        self,
        sessions: list[dict[str, Any]],
        messages: dict[str, list[dict[str, Any]]],
    ) -> None:
        self.wxid = "wxid_bot"
        self._sessions = sessions
        self._messages = messages

    def get_sessions(self, limit: int = 60) -> list[dict[str, Any]]:
        return self._sessions[:limit]

    def get_messages(self, chat_id: str, limit: int = 25) -> list[dict[str, Any]]:
        return self._messages.get(chat_id, [])[:limit]


def message_row(local_id: int, *, create_time: int, sender: str = "wxid_a") -> dict[str, Any]:
    return {
        "local_id": local_id,
        "create_time": create_time,
        "sender_username": sender,
        "nick_name": "小明",
        "type": "文本",
        "content": f"消息 {local_id}",
    }


def db_with(rows: list[dict[str, Any]], *, chat_id: str = "c-group-1") -> FakeDb:
    return FakeDb(
        sessions=[{"username": chat_id, "nick_name": "技术群", "last_time": 1}],
        messages={chat_id: rows},
    )


def test_first_poll_returns_messages_after_backlog() -> None:
    now = int(time.time())
    db = db_with([message_row(1, create_time=now - 5), message_row(2, create_time=now - 1)])
    source = WechatDbSource(db, startup_backlog_seconds=60)

    messages = source.poll()

    assert [message.local_id for message in messages] == [1, 2]


def test_backlog_older_than_window_is_skipped() -> None:
    now = int(time.time())
    db = db_with([message_row(1, create_time=now - 10_000), message_row(2, create_time=now - 1)])
    source = WechatDbSource(db, startup_backlog_seconds=60)

    messages = source.poll()

    assert [message.local_id for message in messages] == [2]


def test_cursor_prevents_reemission() -> None:
    now = int(time.time())
    db = db_with([message_row(1, create_time=now - 5), message_row(2, create_time=now - 1)])
    source = WechatDbSource(db, startup_backlog_seconds=600)

    assert len(source.poll()) == 2
    assert source.poll() == []

    db._messages["c-group-1"].append(message_row(3, create_time=now))
    assert [message.local_id for message in source.poll()] == [3]


def test_whitelist_filters_other_chats() -> None:
    now = int(time.time())
    db = FakeDb(
        sessions=[
            {"username": "c-group-1", "nick_name": "技术群"},
            {"username": "c-group-2", "nick_name": "别的群"},
        ],
        messages={
            "c-group-1": [message_row(1, create_time=now - 1)],
            "c-group-2": [message_row(1, create_time=now - 1)],
        },
    )
    source = WechatDbSource(db, whitelist=("c-group-1",), startup_backlog_seconds=60)

    messages = source.poll()

    assert {message.chat_id for message in messages} == {"c-group-1"}


def test_official_accounts_are_ignored() -> None:
    now = int(time.time())
    db = FakeDb(
        sessions=[
            {"username": "gh_123456", "nick_name": "公众号"},
            {"username": "c-group-1", "nick_name": "技术群"},
        ],
        messages={
            "gh_123456": [message_row(1, create_time=now - 1)],
            "c-group-1": [message_row(1, create_time=now - 1)],
        },
    )
    source = WechatDbSource(db, startup_backlog_seconds=60)

    assert {message.chat_id for message in source.poll()} == {"c-group-1"}


def test_group_detection_by_chatroom_suffix() -> None:
    now = int(time.time())
    db = db_with([message_row(1, create_time=now - 1)], chat_id="12345@chatroom")
    source = WechatDbSource(db, startup_backlog_seconds=60)

    assert source.poll()[0].is_group is True


def test_direct_chat_is_not_group() -> None:
    now = int(time.time())
    db = db_with([message_row(1, create_time=now - 1)], chat_id="wxid_friend")
    source = WechatDbSource(db, startup_backlog_seconds=60)

    assert source.poll()[0].is_group is False


def test_message_text_and_sender_are_mapped() -> None:
    now = int(time.time())
    db = db_with([message_row(7, create_time=now - 1, sender="wxid_zzz")])
    source = WechatDbSource(db, startup_backlog_seconds=60)

    message = source.poll()[0]

    assert message.sender_id == "wxid_zzz"
    assert message.text == "消息 7"
    assert message.msg_type == "文本"
