from __future__ import annotations

import logging
import time
from typing import Any
from unittest.mock import Mock

import pytest
import zstandard

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.mapper import to_canonical_event
from nexus_channel_wechat.policy import ChatAccessPolicy
from nexus_channel_wechat.source import WechatDbSource


class FakeDb:
    def __init__(
        self,
        sessions: list[dict[str, Any]],
        messages: dict[str, list[dict[str, Any]]],
        *,
        self_info: dict[str, Any] | None = None,
        nicknames: dict[str, str] | None = None,
    ) -> None:
        self.wxid = "wxid_bot"
        self._sessions = sessions
        self._messages = messages
        self._self_info = self_info or {}
        self._nicknames = nicknames or {}
        self.message_queries: list[str] = []
        self.nickname_queries: list[str] = []

    def get_sessions(self, limit: int = 60) -> list[dict[str, Any]]:
        return self._sessions[:limit]

    def get_messages(self, chat_id: str, limit: int = 25) -> list[dict[str, Any]]:
        self.message_queries.append(chat_id)
        return self._messages.get(chat_id, [])[:limit]

    def get_self_info(self) -> dict[str, Any]:
        return self._self_info

    def get_nickname(self, user: str) -> str:
        self.nickname_queries.append(user)
        return self._nicknames.get(user, user)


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


def test_zero_backlog_accepts_message_from_source_startup_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "time", lambda: 100.9)
    db = db_with([message_row(1, create_time=100)])
    source = WechatDbSource(db, startup_backlog_seconds=0)

    messages = source.poll()

    assert [message.local_id for message in messages] == [1]


def test_backlog_is_still_skipped_after_an_empty_first_round() -> None:
    """首轮读不到消息时，第二轮不能把历史当成新消息重放。"""
    now = int(time.time())
    db = db_with([])
    source = WechatDbSource(db, startup_backlog_seconds=60)
    assert source.poll() == []

    db._messages["c-group-1"] = [message_row(1, create_time=now - 10_000)]
    assert source.poll() == []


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


def test_test_chat_filter_narrows_even_a_broader_access_policy(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="nexus.channel.wechat.source")
    now = int(time.time())
    db = FakeDb(
        sessions=[
            {"username": "creator-chat", "nick_name": "creator"},
            {"username": "other-chat", "nick_name": "other"},
        ],
        messages={
            "creator-chat": [message_row(1, create_time=now - 1)],
            "other-chat": [message_row(1, create_time=now - 1)],
        },
    )
    policy = Mock(
        current_policy=Mock(
            return_value=ChatAccessPolicy(
                allow=frozenset(),
                deny=frozenset(),
                empty_means_all=True,
            )
        )
    )
    source = WechatDbSource(
        db,
        policy_refresher=policy,
        test_chat_id="creator-chat",
        startup_backlog_seconds=60,
    )

    messages = source.poll()

    assert [message.chat_id for message in messages] == ["creator-chat"]
    assert db.message_queries == ["creator-chat"]
    assert "source.test_chat_scope status=available" in caplog.text
    assert "source.test_chat_poll polls=1 rows=1 emitted=1" in caplog.text


def test_test_chat_scope_logs_when_creator_session_is_not_found(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="nexus.channel.wechat.source")
    source = WechatDbSource(db_with([]), test_chat_id="missing-chat")

    assert source.poll() == []
    assert "source.test_chat_scope status=not_found" in caplog.text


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


# ---------------------------------------------------------------- 群消息前缀
def test_group_sender_prefix_is_stripped() -> None:
    now = int(time.time())
    row = message_row(9, create_time=now - 1, sender="wxid_zzz")
    row["content"] = "wxid_zzz:\n我们能做到吗"
    db = db_with([row], chat_id="12345@chatroom")
    source = WechatDbSource(db, startup_backlog_seconds=60)

    message = source.poll()[0]

    assert message.text == "我们能做到吗"
    assert message.raw_content == "我们能做到吗"


def test_self_message_without_prefix_is_untouched() -> None:
    now = int(time.time())
    row = message_row(9, create_time=now - 1, sender="wxid_bot")
    row["content"] = "链路已握手"
    db = db_with([row], chat_id="12345@chatroom")
    source = WechatDbSource(db, self_wxid="wxid_bot", startup_backlog_seconds=60)

    assert source.poll()[0].text == "链路已握手"


def test_prefix_of_someone_else_is_not_stripped() -> None:
    now = int(time.time())
    row = message_row(9, create_time=now - 1, sender="wxid_zzz")
    row["content"] = "wxid_other:\n正文"
    db = db_with([row], chat_id="12345@chatroom")
    source = WechatDbSource(db, startup_backlog_seconds=60)

    assert source.poll()[0].text == "wxid_other:\n正文"


def test_system_messages_are_skipped() -> None:
    now = int(time.time())
    recall = message_row(9, create_time=now - 1, sender="")
    recall["type"] = "系统消息"
    recall["content"] = '<sysmsg type="revokemsg"><revokemsg>撤回了一条消息</revokemsg></sysmsg>'
    normal = message_row(10, create_time=now - 1)
    db = db_with([recall, normal], chat_id="12345@chatroom")
    source = WechatDbSource(db, startup_backlog_seconds=60)

    messages = source.poll()

    assert [message.local_id for message in messages] == [10]


# --------------------------------------------------------------------- @ 我
def _db_with_mention(content: str, *, sender: str = "wxid_zzz") -> FakeDb:
    now = int(time.time())
    row = message_row(11, create_time=now - 1, sender=sender)
    row["content"] = content
    return FakeDb(
        sessions=[{"username": "12345@chatroom", "nick_name": "技术群"}],
        messages={"12345@chatroom": [row]},
        self_info={"username": "wxid_bot", "nick_name": "肥鱼", "remark": ""},
    )


def test_mention_by_nickname_is_detected() -> None:
    source = WechatDbSource(
        _db_with_mention("@肥鱼\u2005你看这个"), self_wxid="wxid_bot", startup_backlog_seconds=60
    )

    assert source.poll()[0].mentions_me is True


def test_mention_by_remark_is_detected() -> None:
    db = _db_with_mention("@老鱼 你在吗")
    db._self_info = {"username": "wxid_bot", "nick_name": "肥鱼", "remark": "老鱼"}
    source = WechatDbSource(db, self_wxid="wxid_bot", startup_backlog_seconds=60)

    assert source.poll()[0].mentions_me is True


def test_longer_nickname_is_not_a_mention() -> None:
    source = WechatDbSource(
        _db_with_mention("@肥鱼干 你好"), self_wxid="wxid_bot", startup_backlog_seconds=60
    )

    assert source.poll()[0].mentions_me is False


def test_own_message_is_never_a_mention() -> None:
    source = WechatDbSource(
        _db_with_mention("@肥鱼 自问自答", sender="wxid_bot"),
        self_wxid="wxid_bot",
        startup_backlog_seconds=60,
    )

    assert source.poll()[0].mentions_me is False


def test_mention_by_wxid_still_works() -> None:
    source = WechatDbSource(
        _db_with_mention("@wxid_bot 帮忙看下"), self_wxid="wxid_bot", startup_backlog_seconds=60
    )

    assert source.poll()[0].mentions_me is True


@pytest.mark.parametrize("compressed", [False, True])
def test_real_mention_list_survives_source_and_mapper(compressed: bool) -> None:
    db = _db_with_mention("@肥鱼\u2005这里的同名昵称不是机器人")
    xml = b"<msgsource><atuserlist><![CDATA[wxid_other,wxid_other]]></atuserlist></msgsource>"
    row = db._messages["12345@chatroom"][0]
    row["source"] = zstandard.ZstdCompressor().compress(xml) if compressed else xml.decode()
    raw = WechatDbSource(db, self_wxid="wxid_bot", startup_backlog_seconds=60).poll()[0]
    assert raw.mentions_me is False
    assert raw.mentioned_user_ids == ("wxid_other",)
    event = to_canonical_event(raw, config=ChannelConfig(self_wxid="wxid_bot"))
    assert event["mentions"] == [{"kind": "user", "channel_user_id": "wxid_other"}]


def test_mixed_mentions_preserve_both_targets_without_duplicate_self() -> None:
    db = _db_with_mention("@肥鱼\u2005@小明\u2005一起看看")
    db._messages["12345@chatroom"][0]["source"] = (
        "<msgsource><atuserlist>wxid_bot,wxid_friend</atuserlist></msgsource>"
    )
    raw = WechatDbSource(db, self_wxid="wxid_bot", startup_backlog_seconds=60).poll()[0]
    assert raw.mentions_me
    event = to_canonical_event(raw, config=ChannelConfig(self_wxid="wxid_bot"))
    assert [item["channel_user_id"] for item in event["mentions"]] == ["wxid_bot", "wxid_friend"]


def test_invalid_mention_xml_is_logged_without_leaking_source(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = _db_with_mention("普通消息")
    db._messages["12345@chatroom"][0]["source"] = "<msgsource>private-invalid"
    raw = WechatDbSource(db, self_wxid="wxid_bot", startup_backlog_seconds=60).poll()[0]
    assert raw.mentioned_user_ids == ()
    assert "mention_source_invalid" in caplog.text
    assert "private-invalid" not in caplog.text


def test_compressed_mention_metadata_is_bounded(caplog: pytest.LogCaptureFixture) -> None:
    db = _db_with_mention("普通消息")
    db._messages["12345@chatroom"][0]["source"] = zstandard.ZstdCompressor().compress(
        b"<msgsource>" + b" " * (64 * 1024) + b"</msgsource>"
    )
    raw = WechatDbSource(db, self_wxid="wxid_bot", startup_backlog_seconds=60).poll()[0]
    assert raw.mentioned_user_ids == ()
    assert "mention_source_invalid" in caplog.text


# --------------------------------------------------------- 发言人显示名
def _row_without_nickname(local_id: int, *, sender: str) -> dict[str, Any]:
    now = int(time.time())
    row = message_row(local_id, create_time=now - 10 + local_id, sender=sender)
    row.pop("nick_name")
    return row


def test_sender_name_falls_back_to_exact_contact_lookup() -> None:
    """消息行里没有昵称时，按 wxid 精确查一次 contact.db。

    2026-11-23：`get_messages` 的行里没有 nick_name，事件里的
    `sender.display_name` 一直是 null，平台侧 28 个身份全是 NULL，
    模型只能看到「成员1/成员2」——介绍过的人隔天就不认识。
    """
    db = FakeDb(
        sessions=[{"username": "c-group-1", "nick_name": "技术群"}],
        messages={"c-group-1": [_row_without_nickname(1, sender="wxid_a")]},
        nicknames={"wxid_a": "茶云"},
    )
    source = WechatDbSource(db, startup_backlog_seconds=60)

    raw = source.poll()[0]
    event = to_canonical_event(raw, config=ChannelConfig())

    assert raw.sender_name == "茶云"
    assert event["sender"]["display_name"] == "茶云"


def test_sender_name_lookup_is_cached_per_person() -> None:
    db = FakeDb(
        sessions=[{"username": "c-group-1", "nick_name": "技术群"}],
        messages={
            "c-group-1": [
                _row_without_nickname(1, sender="wxid_a"),
                _row_without_nickname(2, sender="wxid_a"),
                _row_without_nickname(3, sender="wxid_b"),
            ]
        },
        nicknames={"wxid_a": "茶云", "wxid_b": "Blue"},
    )
    source = WechatDbSource(db, startup_backlog_seconds=60)

    names = [message.sender_name for message in source.poll()]

    assert names == ["茶云", "茶云", "Blue"]
    assert db.nickname_queries == ["wxid_a", "wxid_b"]


def test_unknown_sender_keeps_empty_name() -> None:
    """查不到就留空，不能把 wxid 当名字写进 Prompt。"""
    db = FakeDb(
        sessions=[{"username": "c-group-1", "nick_name": "技术群"}],
        messages={"c-group-1": [_row_without_nickname(1, sender="wxid_stranger")]},
    )
    source = WechatDbSource(db, startup_backlog_seconds=60)

    assert source.poll()[0].sender_name == ""
