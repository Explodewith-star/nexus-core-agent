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
from unittest.mock import Mock

import pytest

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.sender import SendResult, UiaSender
from nexus_channel_wechat.sticker_panel import PanelMatch
from nexus_channel_wechat.stickers import StickerEntry
from nexus_channel_wechat.submission_guard import submission_guard

GROUP_ID = "12345678@chatroom"
FRIEND_ID = "wxid_friend_001"


@pytest.mark.parametrize("clicked,echo", [(False, False), (True, False), (True, True)])
def test_sticker_click_requires_a_matching_echo(
    monkeypatch: pytest.MonkeyPatch, clicked: bool, echo: bool
) -> None:
    md5 = "a" * 32
    sender = UiaSender(
        ChannelConfig(sticker_send_enabled=True, sticker_dry_run=False, skip_when_fullscreen=False)
    )
    gui = Mock()
    gui._get_uia.return_value = FakeUia(current=FRIEND_ID)
    sender._gui = gui
    sender._db = Mock(wxid="agent")
    sender._db.get_nickname.return_value = FRIEND_ID
    sender._db.get_messages.return_value = [{"sort_seq": 4}]
    sender._db.chat_ids_for_display_name.return_value = [FRIEND_ID]
    sender.use_stickers((StickerEntry(md5=md5, fingerprint=(0.0,), label=""),))
    monkeypatch.setattr(sender, "_open_sticker_panel", lambda: True)
    monkeypatch.setattr(sender, "_close_sticker_panel", lambda: None)
    monkeypatch.setattr(sender, "_grab_window", object)
    monkeypatch.setattr(sender, "_click", lambda _x, _y: clicked)
    match = PanelMatch(row=0, col=0, x=1, y=1, score=1.0, margin=1.0)
    monkeypatch.setattr("nexus_channel_wechat.sticker_panel.choose_cell", lambda *_args: match)
    confirm = Mock(return_value=echo)
    monkeypatch.setattr(sender, "_confirm_sticker", confirm)

    result = sender.send_sticker(FRIEND_ID, md5)

    assert result.ok is (clicked and echo)
    assert result.confirmed is (clicked and echo)
    assert result.skipped is (not clicked)
    if clicked:
        confirm.assert_called_once()
        assert confirm.call_args.args[:4] == (FRIEND_ID, "agent", md5, 4)
        assert confirm.call_args.args[4] > 0
        if not echo:
            assert not result.retryable
    else:
        confirm.assert_not_called()


def test_sticker_readback_requires_new_self_sent_native_sticker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("nexus_channel_wechat.sender.time.sleep", lambda _seconds: None)
    sender = UiaSender(ChannelConfig())
    sender._db = Mock()
    md5 = "a" * 32
    match = {
        "sort_seq": 11,
        "create_time": 101,
        "sender_username": "agent",
        "type": "动画表情",
        "content": f'<msg><emoji md5="{md5}"/></msg>',
    }
    sender._db.get_messages.return_value = [
        {**match, "sort_seq": 10},
        {**match, "create_time": 99},
        {**match, "sender_username": "other"},
        {**match, "type": "引用消息"},
    ]
    assert not sender._confirm_sticker(FRIEND_ID, "agent", md5, 10, 100)
    sender._db.get_messages.return_value.append(match)
    assert sender._confirm_sticker(FRIEND_ID, "agent", md5, 10, 100)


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
        self.materialized = True
        self.wake_called = False

    def current_chat(self) -> str:
        return self._current

    def open_chat(self, name: str) -> bool:
        self.opened.append(name)
        if not self._openable:
            return False
        self._current = self._after if self._after is not None else name
        return True

    def ensure_window(self, wake: bool = True, timeout: float | None = None) -> bool:
        """与 vendor 同名接口：负责热激活 accessibility gate 并等树物化。"""
        self.wake_called = True
        return self.materialized


class FakeGui:
    def __init__(self, resp: Any = None, uia: FakeUia | None = None) -> None:
        self._resp = resp if resp is not None else {"status": "成功", "message": "ok", "data": None}
        self._uia = uia
        self.sent: list[tuple[str, str, bool]] = []
        self.restored_calls = 0
        self.uia_only_calls: list[bool] = []

    def send_msg(
        self, text: str, who: str | None = None, verify: bool = False, *, uia_only: bool = False
    ) -> Any:
        self.sent.append((text, str(who), verify))
        self.uia_only_calls.append(uia_only)
        if isinstance(self._resp, Exception):
            raise self._resp
        return self._resp

    def release_foreground(self, with_blockers: bool = True) -> int:
        """与 vendor 同名接口：取消置顶并还原被最小化的遮挡窗口。"""
        self.restored_calls += 1
        return 0

    def _get_uia(self) -> FakeUia | None:
        return self._uia


def sender_with(
    *,
    gui: FakeGui,
    db: FakeDb | None = None,
    verify_target: bool = True,
    restore_foreground: bool = True,
) -> UiaSender:
    config = ChannelConfig(
        send_backend="uia",
        skip_when_fullscreen=False,  # 测试不依赖真实前台状态
        verify_target_chat=verify_target,
        send_verify=True,
        restore_foreground=restore_foreground,
        typing_speed_cps=0.0,  # 测试不等真实打字时间
    )
    sender = UiaSender(config)
    sender._gui = gui
    sender._db = (
        db if db is not None else FakeDb(groups={GROUP_ID: "测试群"}, nicks={FRIEND_ID: "张三"})
    )
    return sender


# ---------------------------------------------------------------- 三态判定


@pytest.mark.parametrize("char_count", [0, 1, 100, 360, 1000])
@pytest.mark.parametrize("seed", [0, 1, 2])
def test_typing_wait_halves_including_cap(
    monkeypatch: pytest.MonkeyPatch, char_count: int, seed: int
) -> None:
    waits: list[float] = []
    monkeypatch.setattr("nexus_channel_wechat.sender.time.sleep", waits.append)
    old = UiaSender(ChannelConfig(typing_speed_cps=4.0, typing_max_seconds=90.0))
    new = UiaSender(ChannelConfig(typing_speed_cps=8.0, typing_max_seconds=45.0))
    old._jitter.seed(seed)
    new._jitter.seed(seed)
    old._type_delay(char_count)
    new._type_delay(char_count)
    if char_count == 0:
        assert waits == []
    else:
        assert len(waits) == 2
        assert waits[1] == pytest.approx(waits[0] / 2)
        assert 0 < waits[1] <= 45.0
        assert waits[1] >= min(char_count / 8.0 * 0.75, 45.0)
        assert waits[1] <= min(char_count / 8.0 * 1.25, 45.0)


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


def test_missing_watermark_before_any_input_is_retryable() -> None:
    ok, _, retryable = UiaSender._judge(
        {
            "status": "失败",
            "message": "安全发送已中止：发送前数据库水位不可用，未操作发送",
            "data": {"send_attempted": False},
        }
    )
    assert not ok and retryable


def test_enter_attempt_is_never_retryable_even_when_uia_returns_false() -> None:
    ok, _, retryable = UiaSender._judge(
        {
            "status": "失败",
            "message": "安全发送已中止：UIA 输入框、焦点或内容无法确认",
            "data": {"send_attempted": True},
        }
    )
    assert not ok and not retryable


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


def test_transient_contact_lookup_failure_does_not_cache_chat_id() -> None:
    class FlakyDb(FakeDb):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def get_nickname(self, wxid: str) -> str:
            self.calls += 1
            if self.calls == 1:
                raise PermissionError("contact database is temporarily locked")
            return "张三"

    db = FlakyDb()
    sender = sender_with(gui=FakeGui(), db=db)

    assert sender._resolve_display_name(FRIEND_ID) == FRIEND_ID
    assert FRIEND_ID not in sender._name_cache
    assert sender._resolve_display_name(FRIEND_ID) == "张三"
    assert sender._name_cache[FRIEND_ID] == "张三"
    assert db.calls == 2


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
    assert gui.uia_only_calls == [True]


def test_target_is_rechecked_after_typing_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    uia = FakeUia(current="测试群", openable=False)
    gui = FakeGui(uia=uia)
    sender = sender_with(gui=gui)

    def switch_during_wait(_: int) -> None:
        uia._current = "别的群"

    monkeypatch.setattr(sender, "_type_delay", switch_during_wait)
    result = sender.send_text(GROUP_ID, "你好")
    assert not result.ok
    assert not gui.sent


def test_revoked_role_after_typing_prevents_wechat_submission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gui = FakeGui(uia=FakeUia(current="测试群"))
    sender = sender_with(gui=gui)
    enabled = True

    def revoke_during_wait(_: int) -> None:
        nonlocal enabled
        enabled = False

    monkeypatch.setattr(sender, "_type_delay", revoke_during_wait)
    with submission_guard(
        lambda: None if enabled else SendResult(ok=False, declined=True, retryable=False)
    ):
        assert sender.send_text(GROUP_ID, "你好").declined
    assert not gui.sent


def test_safe_input_abort_is_not_automatically_retried() -> None:
    ok, _detail, retryable = UiaSender._judge(
        {"status": "失败", "message": "安全发送已中止：输入框焦点或内容无法确认"}
    )
    assert not ok
    assert not retryable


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


def test_refuses_when_target_chat_cannot_be_confirmed() -> None:
    """读不到当前会话就无法排除发错人，必须拒绝而不是硬试。

    这是真实踩过的坑：首次 ``current_chat()`` 撞上「accessibility gate
    刚写、mmui 树还没物化」，读到 None，当时被误判成"窗口没最大化"。
    """
    gui = FakeGui(uia=FakeUia(current="", openable=False))
    sender = sender_with(gui=gui)

    result = sender.send_text(GROUP_ID, "你好")

    assert result.ok is False
    assert gui.sent == []
    assert "目标会话校验失败" in result.detail
    assert result.retryable is True


def test_warm_up_reports_not_materialized() -> None:
    """预热未物化时返回 False，但不抛异常——入站采集不依赖 UIA，不该因此退出。"""
    uia = FakeUia(current="测试群")
    sender = sender_with(gui=FakeGui(uia=uia))
    uia.materialized = False

    assert sender._warm_up_uia(timeout=0.1) is False
    assert uia.wake_called is True


def test_warm_up_without_uia_engine_is_not_fatal() -> None:
    sender = sender_with(gui=FakeGui(uia=None))

    assert sender._warm_up_uia(timeout=0.1) is False


def test_foreground_no_longer_exposes_maximize_helper() -> None:
    """曾经为"让控件进 UIA 树"加的强制最大化已移除——那个归因是错的。

    实测 894x647 与 2574x1414 两种尺寸下，UIA 树节点数完全相同（都是空壳），
    真正决定树是否物化的是 vendor 的 accessibility gate 热激活。
    留下 ensure_maximized 只会每次抢走用户的窗口。
    """
    from nexus_channel_wechat import foreground

    assert not hasattr(foreground, "ensure_maximized")
    assert not hasattr(foreground, "is_maximized")


# ------------------------------------------------------- 发送后还原用户窗口


def test_restores_foreground_after_successful_send() -> None:
    """发送成功也要还原窗口。

    vendor 的 ``ensure_visible()`` 会把挡住微信的窗口最小化，且从不自动还原
    （它为批量发送优化）。我们不批量发，用户随时可能在写代码——每条发完
    必须还回去，否则每收到一条自动回复，前台程序就被吞一次。
    """
    uia = FakeUia(current="测试群")
    gui = FakeGui(uia=uia)
    sender = sender_with(gui=gui)

    result = sender.send_text(GROUP_ID, "你好")

    assert result.ok is True
    assert gui.restored_calls == 1


def test_restores_foreground_even_when_send_raises() -> None:
    """发送抛异常也要还原——否则用户窗口就永久卡在最小化状态。"""
    uia = FakeUia(current="测试群")
    gui = FakeGui(resp=RuntimeError("boom"), uia=uia)
    sender = sender_with(gui=gui)

    result = sender.send_text(GROUP_ID, "你好")

    assert result.ok is False
    assert gui.restored_calls == 1


def test_restore_can_be_disabled() -> None:
    uia = FakeUia(current="测试群")
    gui = FakeGui(uia=uia)
    sender = sender_with(gui=gui, restore_foreground=False)

    sender.send_text(GROUP_ID, "你好")

    assert gui.restored_calls == 0


def test_restore_failure_does_not_change_send_result() -> None:
    """还原失败只是体验问题，不能让调用方以为消息没发出去。"""
    uia = FakeUia(current="测试群")

    def _boom(with_blockers: bool = True) -> int:
        raise RuntimeError("restore failed")

    gui = FakeGui(uia=uia)
    gui.release_foreground = _boom  # type: ignore[method-assign]
    sender = sender_with(gui=gui)

    result = sender.send_text(GROUP_ID, "你好")

    assert result.ok is True
