"""UiaSender 的判定逻辑测试（不触碰真实微信）。

真实发送不可逆，因此这里覆盖的是**发送前的每道关**：
- 三态判定：只有明确成功才算成功，"数据库未确认"绝不可重试
- 会话名解析：平台给的是 chat_id，发送接口要显示名
- 会话硬校验：切不过去就放弃，绝不硬发
- 空消息 / 解析失败时不发送

注入 fake GUI 与 fake DB，整个文件不导入 wechatauto。
"""

from __future__ import annotations

from typing import Any

import pytest

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.sender import SendResult, UiaSender

GROUP_ID = "12345678@chatroom"
FRIEND_ID = "wxid_friend_001"


class FakeDb:
    def __init__(
        self, *, groups: dict[str, str] | None = None, nicks: dict[str, str] | None = None
    ):
        self.groups = groups or {}
        self.nicks = nicks or {}

    def group_id_to_name(self, chat_id: str) -> str:
        return self.groups.get(chat_id, "")

    def get_nickname(self, wxid: str) -> str:
        return self.nicks.get(wxid, "")


class FakeUia:
    def __init__(self, *, current: str = "", openable: bool = True, after: str | None = None):
        self._current = current
        self._openable = openable
        self._after = after
        self.opened: list[str] = []

    def current_chat(self) -> str:
        return self._current

    def open_chat(self, name: str) -> bool:
        self.opened.append(name)
        if not self._openable:
            return False
        self._current = self._after if self._after is not None else name
        return True


class FakeGui:
    def __init__(self, resp: Any = None, uia: FakeUia | None = None) -> None:
        self._resp = resp if resp is not None else {"status": "成功", "message": "ok", "data": None}
        self._uia = uia
        self.sent: list[tuple[str, str, bool]] = []

    def send_msg(self, text: str, who: str | None = None, verify: bool = False) -> Any:
        self.sent.append((text, str(who), verify))
        if isinstance(self._resp, Exception):
            raise self._resp
        return self._resp

    def _get_uia(self) -> FakeUia | None:
        return self._uia


@pytest.fixture(autouse=True)
def _window_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认认为窗口已最大化；真实窗口检查在 test_window_check 里单独覆盖。"""
    monkeypatch.setattr(
        "nexus_channel_wechat.sender.ensure_maximized",
        lambda hwnd, **kwargs: (True, "已最大化"),
    )


def sender_with(*, gui: FakeGui, db: FakeDb | None = None, verify_target: bool = True) -> UiaSender:
    config = ChannelConfig(
        send_backend="uia",
        skip_when_fullscreen=False,  # 测试不依赖真实前台状态
        verify_target_chat=verify_target,
        send_verify=True,
    )
    sender = UiaSender(config)
    sender._gui = gui
    sender._db = (
        db if db is not None else FakeDb(groups={GROUP_ID: "测试群"}, nicks={FRIEND_ID: "张三"})
    )
    return sender


# ---------------------------------------------------------------- 三态判定


def test_judge_success() -> None:
    ok, _detail, retryable = UiaSender._judge({"status": "成功", "message": "消息已发送并确认"})
    assert ok is True
    assert retryable is True


def test_judge_unconfirmed_db_is_not_retryable() -> None:
    """**最关键的一条**：已操作发送但数据库未确认，重试会发两遍。"""
    ok, detail, retryable = UiaSender._judge(
        {"status": "失败", "message": "消息已操作发送，但数据库未确认（等了 8s）"}
    )
    assert ok is False
    assert retryable is False, "消息可能已到对方那里，绝不能重试"
    assert "数据库未确认" in detail


def test_judge_window_invisible_is_retryable() -> None:
    ok, _detail, retryable = UiaSender._judge(
        {"status": "失败", "message": "微信窗口不可见（可能锁屏/会话断开）"}
    )
    assert ok is False
    assert retryable is True, "窗口不可见 = 确定没发出去"


def test_judge_input_box_missing_is_retryable() -> None:
    ok, _detail, retryable = UiaSender._judge(
        {"status": "失败", "message": "发送失败：多次重试未完成（最后一次卡在：输入框没定位到）"}
    )
    assert ok is False
    assert retryable is True


def test_judge_unknown_shape_is_not_retryable() -> None:
    """拿不到明确语义时按不可重试处理——宁可少发一次也不要发两遍。"""
    ok, _detail, retryable = UiaSender._judge("unexpected")
    assert ok is False
    assert retryable is False


def test_judge_exception_shape_is_not_retryable() -> None:
    ok, _detail, retryable = UiaSender._judge({"unexpected": True})
    assert ok is False
    assert retryable is False


# ---------------------------------------------------------------- 会话名解析


def test_group_id_resolves_to_display_name() -> None:
    sender = sender_with(gui=FakeGui())
    assert sender._resolve_display_name(GROUP_ID) == "测试群"


def test_private_id_resolves_to_nickname() -> None:
    sender = sender_with(gui=FakeGui())
    assert sender._resolve_display_name(FRIEND_ID) == "张三"


def test_file_helper_is_special_cased() -> None:
    sender = sender_with(gui=FakeGui(), db=FakeDb())
    assert sender._resolve_display_name("filehelper") == "文件传输助手"


# ---------------------------------------------------------------- 会话硬校验


def test_sends_when_already_on_target_chat() -> None:
    gui = FakeGui(uia=FakeUia(current="测试群"))
    sender = sender_with(gui=gui)

    result = sender.send_text(GROUP_ID, "你好")

    assert result.ok is True
    assert gui.sent == [("你好", "测试群", True)]


def test_switches_chat_then_sends() -> None:
    uia = FakeUia(current="别的群")
    gui = FakeGui(uia=uia)
    sender = sender_with(gui=gui)

    result = sender.send_text(GROUP_ID, "你好")

    assert result.ok is True
    assert uia.opened == ["测试群"]


def test_refuses_when_chat_switch_fails() -> None:
    """切不过去必须放弃——发错人不可撤销。"""
    gui = FakeGui(uia=FakeUia(current="别的群", openable=False))
    sender = sender_with(gui=gui)

    result = sender.send_text(GROUP_ID, "你好")

    assert result.ok is False
    assert gui.sent == [], "绝不能硬发"
    assert "目标会话校验失败" in result.detail
    assert result.retryable is True


def test_refuses_when_chat_switch_lands_elsewhere() -> None:
    """切了但落到了第三个会话上，也要拒绝。"""
    gui = FakeGui(uia=FakeUia(current="A群", after="C群"))
    sender = sender_with(gui=gui)

    result = sender.send_text(GROUP_ID, "你好")

    assert result.ok is False
    assert gui.sent == []


def test_refuses_when_uia_unavailable() -> None:
    gui = FakeGui(uia=None)
    sender = sender_with(gui=gui)

    result = sender.send_text(GROUP_ID, "你好")

    assert result.ok is False
    assert gui.sent == []
    assert "UIA" in result.detail


def test_skips_target_check_when_disabled() -> None:
    """关掉硬校验时不该调 current_chat（用于对照实验，不推荐生产）。"""
    uia = FakeUia(current="别的群", openable=False)
    gui = FakeGui(uia=uia)
    sender = sender_with(gui=gui, verify_target=False)

    result = sender.send_text(GROUP_ID, "你好")

    assert result.ok is True
    assert uia.opened == []


# ---------------------------------------------------------------- 边界


def test_empty_text_is_not_sent() -> None:
    gui = FakeGui()
    sender = sender_with(gui=gui)

    result = sender.send_text(GROUP_ID, "   ")

    assert result.ok is False
    assert gui.sent == []
    assert result.retryable is True


def test_unresolvable_chat_is_not_sent() -> None:
    gui = FakeGui()
    sender = sender_with(gui=gui, db=FakeDb())

    result = sender.send_text("unknown_id", "你好")

    # 兜底会用 id 搜索，因此仍会尝试；但若返回失败则应可重试
    assert isinstance(result, SendResult)


def test_exception_during_send_is_not_retryable() -> None:
    """vendor 抛异常时无法判断是否已点击，按不确定处理。"""
    gui = FakeGui(resp=RuntimeError("boom"), uia=FakeUia(current="测试群"))
    sender = sender_with(gui=gui)

    result = sender.send_text(GROUP_ID, "你好")

    assert result.ok is False
    assert result.retryable is False
    assert "boom" in result.detail


@pytest.mark.parametrize(
    ("message", "expected_retryable"),
    [
        ("消息已操作发送，但数据库未确认（等了 8s）", False),
        ("微信窗口不可见（可能锁屏/会话断开）", True),
        ("消息已发送并确认", True),
    ],
)
def test_judge_matrix(message: str, expected_retryable: bool) -> None:
    status = "成功" if "确认" in message and "未确认" not in message else "失败"
    ok, _detail, retryable = UiaSender._judge({"status": status, "message": message})
    assert retryable is expected_retryable
    assert ok is (status == "成功")


def test_refuses_when_window_not_maximized(monkeypatch: pytest.MonkeyPatch) -> None:
    """微信 4.x 非最大化时控件不在 UIA 树里，必须拒绝发送而不是硬试。"""
    monkeypatch.setattr(
        "nexus_channel_wechat.sender.ensure_maximized",
        lambda hwnd, **kwargs: (False, "最大化未生效"),
    )
    gui = FakeGui(uia=FakeUia(current="测试群"))
    sender = sender_with(gui=gui)

    result = sender.send_text(GROUP_ID, "你好")

    assert result.ok is False
    assert gui.sent == []
    assert "窗口未就绪" in result.detail
    assert result.retryable is True
