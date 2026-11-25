"""真 @ 的通道侧：成员表解析 + 发送路径 + 事后 atuserlist 校验。

这一组不导入 vendor、不触碰微信：注入 fake GUI/DB，守的是三件事——
**不在群里就退回普通文本**、**弹层失败绝不当成功也不重试**、
**发完要回读 atuserlist 才算真 @ 成功**（界面上看不出区别，这是唯一硬证据）。
"""

from __future__ import annotations

from typing import Any

import pytest

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.consumer import _mention_targets
from nexus_channel_wechat.members import GroupMembers
from nexus_channel_wechat.sender import UiaSender

GROUP_ID = "12345678@chatroom"
TARGET = "wxid_vjxd2y9fhbd422"
SELF = "wxid_self"


class FakeDb:
    def __init__(
        self,
        *,
        members: list[dict[str, Any]] | None = None,
        messages: list[dict[str, Any]] | None = None,
    ) -> None:
        self._members = members or []
        self._messages = messages or []
        self.wxid = SELF
        self.member_calls = 0

    def group_id_to_name(self, chat_id: str) -> str:
        return "西安桌游"

    def get_nickname(self, wxid: str) -> str:
        # 私聊的会话显示名就是对方的名字；测试里让它和 FakeUia.current_chat 一致。
        return "西安桌游"

    def get_group_members(self, chatroom: str) -> list[dict[str, Any]]:
        self.member_calls += 1
        return self._members

    def get_messages(self, chat_id: str, limit: int = 0) -> list[dict[str, Any]]:
        return self._messages


class FakeUia:
    def current_chat(self) -> str:
        return "西安桌游"

    def ensure_window(self, wake: bool = True, timeout: float | None = None) -> bool:
        return True

    def open_chat(self, name: str) -> bool:
        return True


class FakeGui:
    def __init__(self, *, resp: Any = None, msg_resp: Any = None) -> None:
        self._resp = resp if resp is not None else {"status": "成功", "message": "消息已发送"}
        #: 普通发送路径的返回；默认成功。@ 失败后要退回普通发送，两条路径的返回
        #: 必须能分开配，否则测不出"退回了并且发出去了"。
        self._msg_resp = (
            msg_resp if msg_resp is not None else {"status": "成功", "message": "消息已发送"}
        )
        self.at_calls: list[tuple[str, str, str]] = []
        self.sent: list[tuple[str, str, bool]] = []

    def at_member(self, member: str, text: str, who: str | None = None) -> Any:
        self.at_calls.append((member, text, str(who)))
        if isinstance(self._resp, Exception):
            raise self._resp
        return self._resp

    def send_msg(
        self, text: str, who: str | None = None, verify: bool = False, *, uia_only: bool = False
    ) -> Any:
        self.sent.append((text, str(who), verify))
        return self._msg_resp

    def release_foreground(self, with_blockers: bool = True) -> int:
        return 0

    def _get_uia(self) -> FakeUia:
        return FakeUia()


def _sender(db: FakeDb, gui: FakeGui) -> UiaSender:
    config = ChannelConfig(
        send_backend="uia",
        skip_when_fullscreen=False,
        verify_target_chat=True,
        send_verify=True,
        typing_speed_cps=0.0,
    )
    sender = UiaSender(config)
    sender._gui = gui
    sender._db = db
    sender._members_obj = GroupMembers(db)
    return sender


# ------------------------------------------------------------------ 成员表


def test_member_names_prefer_remark_then_nickname() -> None:
    db = FakeDb(
        members=[
            {"username": TARGET, "nick_name": "李孬蛋", "remark": "孬蛋"},
            {"username": "wxid_other", "nick_name": "茶云", "remark": ""},
        ]
    )

    names = GroupMembers(db).display_names(GROUP_ID)

    assert names[TARGET] == "孬蛋", "微信里显示的是备注名，@ 弹层也按它匹配"
    assert names["wxid_other"] == "茶云"


def test_member_names_are_cached_until_ttl_expires() -> None:
    db = FakeDb(members=[{"username": TARGET, "nick_name": "李孬蛋", "remark": ""}])
    clock = [0.0]
    members = GroupMembers(db, ttl_seconds=60.0)
    members._now = lambda: clock[0]

    members.display_names(GROUP_ID)
    members.display_names(GROUP_ID)
    assert db.member_calls == 1

    clock[0] = 61.0
    members.display_names(GROUP_ID)
    assert db.member_calls == 2


def test_unknown_person_has_no_display_name() -> None:
    db = FakeDb(members=[{"username": TARGET, "nick_name": "李孬蛋", "remark": ""}])

    assert GroupMembers(db).display_name(GROUP_ID, "wxid_nobody") == ""


def test_duplicate_display_names_block_the_mention() -> None:
    """群里两个人同名时宁可只发文本，也不能 @ 错人。

    @ 错人会把一句本该对 A 说的话推到 B 面前，而且只有事后看 atuserlist 才发现。
    """
    db = FakeDb(
        members=[
            {"username": TARGET, "nick_name": "洋哥", "remark": ""},
            {"username": "wxid_other", "nick_name": "洋哥", "remark": ""},
        ]
    )

    assert GroupMembers(db).display_name(GROUP_ID, TARGET) == ""


# ------------------------------------------------------------- 发送路径


def test_mention_uses_the_real_at_path() -> None:
    db = FakeDb(
        members=[{"username": TARGET, "nick_name": "李孬蛋", "remark": "孬蛋"}],
        messages=[
            {
                "sender_username": SELF,
                "content": "@孬蛋\u2005出来一下",
                "source": f"<msgsource><atuserlist>{TARGET}</atuserlist></msgsource>",
            }
        ],
    )
    gui = FakeGui()

    result = _sender(db, gui).send_text(GROUP_ID, "出来一下", mention_channel_user_ids=(TARGET,))

    assert result.ok is True
    assert gui.at_calls == [("孬蛋", "出来一下", "西安桌游")]
    assert gui.sent == [], "真 @ 必须走 at_member，不能用普通粘贴路径"
    assert "mention_unverified" not in result.detail


def test_target_not_in_group_falls_back_to_plain_text() -> None:
    """他不在这个群里：@ 做不到，但话还得说出去。"""
    db = FakeDb(members=[])
    gui = FakeGui()

    result = _sender(db, gui).send_text(GROUP_ID, "他不在群里", mention_channel_user_ids=(TARGET,))

    assert result.ok is True
    assert gui.at_calls == []
    assert gui.sent, "应该退回普通发送"


def test_mention_in_direct_chat_is_ignored() -> None:
    db = FakeDb(members=[{"username": TARGET, "nick_name": "李孬蛋", "remark": ""}])
    gui = FakeGui()

    _sender(db, gui).send_text("wxid_friend_001", "在吗", mention_channel_user_ids=(TARGET,))

    assert gui.at_calls == []
    assert gui.sent


def test_missing_atuserlist_is_reported_but_never_retried() -> None:
    """发完发现 atuserlist 里没有他：只记一笔，绝不重试（重试就是发两遍）。"""
    db = FakeDb(
        members=[{"username": TARGET, "nick_name": "李孬蛋", "remark": ""}],
        messages=[{"sender_username": SELF, "content": "@李孬蛋 出来", "source": ""}],
    )

    result = _sender(db, FakeGui()).send_text(GROUP_ID, "出来", mention_channel_user_ids=(TARGET,))

    assert result.ok is True
    assert result.retryable is False
    assert "mention_unverified" in result.detail


def test_at_path_failure_falls_back_to_plain_text() -> None:
    """弹层里没找到人 = 确定一个字都没发出去 → 立刻退回普通文本。

    卡在"@ 重试"里的后果是整条回复丢掉，用户看到"它不回我"；
    少一个 @ 远比少一句话轻。
    """
    db = FakeDb(members=[{"username": TARGET, "nick_name": "李孬蛋", "remark": ""}])
    gui = FakeGui(resp={"status": "失败", "message": "未在成员列表中找到：李孬蛋"})

    result = _sender(db, gui).send_text(GROUP_ID, "出来", mention_channel_user_ids=(TARGET,))

    assert gui.at_calls, "先试过真 @"
    assert gui.sent, "失败后必须退回普通发送"
    assert result.ok is True


def test_at_path_exception_is_not_retryable() -> None:
    """弹层中途异常时无法判断是否已发出 → 与普通发送同一条规矩：不重试。"""
    db = FakeDb(members=[{"username": TARGET, "nick_name": "李孬蛋", "remark": ""}])

    result = _sender(db, FakeGui(resp=RuntimeError("弹层炸了"))).send_text(
        GROUP_ID, "出来", mention_channel_user_ids=(TARGET,)
    )

    assert result.ok is False
    assert result.retryable is False


def test_ocr_unavailable_sends_plain_text_without_touching_the_panel() -> None:
    """OCR 不可用时**一个 @ 都别试**，直接普通发送。

    2026-11-25 实测：缺 winsdk 时 ``at_member`` 会抛 ModuleNotFoundError，
    被归成"结果不确定"ACK 掉，**6 条已生成的回复一个字都没发出去**
    （09:29 @chiri、09:38/09:45 @李孬蛋、10:06/10:09 @茶云、11:32 @🌠）。
    先问一句"能不能 OCR"，就只少一个 @，话还能说出去。
    """
    db = FakeDb(members=[{"username": TARGET, "nick_name": "李孬蛋", "remark": ""}])
    gui = FakeGui()
    gui.ocr_ready = lambda: False  # type: ignore[attr-defined]

    result = _sender(db, gui).send_text(GROUP_ID, "出来", mention_channel_user_ids=(TARGET,))

    assert gui.at_calls == [], "OCR 不可用时不该去点弹层"
    assert gui.sent, "必须退回普通发送，不能静默丢话"
    assert result.ok is True


# ------------------------------------------------------- 契约字段解析


def test_mention_targets_reads_only_channel_user_ids() -> None:
    payload = {
        "mentions": [
            {"channel_user_id": TARGET, "display_name": "李孬蛋"},
            {"channel_user_id": TARGET},
            {"display_name": "没有身份"},
            "垃圾",
        ]
    }

    assert _mention_targets(payload) == (TARGET,)


@pytest.mark.parametrize("payload", [{}, {"mentions": None}, {"mentions": "x"}])
def test_mention_targets_tolerates_missing_or_malformed(payload: dict[str, Any]) -> None:
    assert _mention_targets(payload) == ()
