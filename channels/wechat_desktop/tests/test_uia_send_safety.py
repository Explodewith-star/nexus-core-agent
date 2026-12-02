"""Run the vendored send methods against fake controls, without importing Windows drivers."""

from __future__ import annotations

import ast
import difflib
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

VENDOR = Path(__file__).resolve().parents[1] / "vendor" / "wechatauto"


@pytest.mark.parametrize("hit_send_surface", [True, False])
def test_voice_submit_accepts_only_the_send_surface(hit_send_surface: bool) -> None:
    # Native Windows recorder exposes the visible arrow and the hit-test layer as siblings.
    panel = SimpleNamespace(ClassName="mmui::ChatVoiceRecordView", GetParentControl=lambda: None)
    send_surface = SimpleNamespace(
        ClassName="mmui::XMouseEventView", GetParentControl=lambda: panel
    )
    layer = SimpleNamespace(GetParentControl=lambda: send_surface)
    button = SimpleNamespace(
        GetParentControl=lambda: layer,
        BoundingRectangle=SimpleNamespace(
            left=10, right=30, top=20, bottom=40, width=lambda: 20, height=lambda: 20
        ),
    )
    hit = SimpleNamespace(GetParentControl=lambda: send_surface if hit_send_surface else panel)
    click = Mock()
    cls = load_methods(
        "uia_driver.py",
        "WeChatUIA",
        {"click_voice_control"},
        _HAS_WIN32=True,
        win32gui=SimpleNamespace(GetForegroundWindow=lambda: 42),
        _find_by=lambda *args: SimpleNamespace(Name="test"),
        auto=SimpleNamespace(
            ControlFromPoint=lambda *args: hit, ControlsAreSame=lambda a, b: a is b, Click=click
        ),
    )
    ui = cls()
    ui._win = SimpleNamespace(NativeWindowHandle=42)
    ui.voice_control = lambda _: button
    assert ui.click_voice_control("send", "test") is hit_send_surface
    assert click.call_count == int(hit_send_surface)


def load_methods(filename: str, class_name: str, methods: set[str], **globals_: Any) -> Any:
    tree = ast.parse((VENDOR / filename).read_text(encoding="utf-8-sig"))
    original = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name
    )
    original.body = [
        node for node in original.body if isinstance(node, ast.FunctionDef) and node.name in methods
    ]
    module = ast.Module(
        body=[
            ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
            original,
        ],
        type_ignores=[],
    )
    namespace: dict[str, Any] = globals_
    # Compile only the original method definitions: no vendor imports or startup actions.
    exec(compile(ast.fix_missing_locations(module), str(VENDOR / filename), "exec"), namespace)  # noqa: S102
    return namespace[class_name]


class Control:
    def __init__(self, driver: Any, *, name: str, aid: str, readable: bool = True) -> None:
        self.driver = driver
        self.Name = name
        self.AutomationId = aid
        self.ControlTypeName = "EditControl"
        self.IsOffscreen = False
        self.readable = readable
        self.value = ""
        self.BoundingRectangle = SimpleNamespace(
            left=0, top=0, right=100, bottom=100, width=lambda: 100, height=lambda: 100
        )

    @property
    def HasKeyboardFocus(self) -> bool:  # noqa: N802
        return self.driver.focus is self

    def GetValuePattern(self) -> Any:  # noqa: N802
        return SimpleNamespace(Value=self.value) if self.readable else None

    def GetLegacyIAccessiblePattern(self) -> None:  # noqa: N802
        return None

    def GetTextPattern(self) -> None:  # noqa: N802
        return None

    def SendKeys(self, text: str, **kwargs: Any) -> None:  # noqa: N802
        # The real dependency calls SetFocus but does not check whether it succeeded.
        self.driver.auto.SendKeys(text, **kwargs)


def driver() -> Any:
    instance_class = load_methods(
        "uia_driver.py",
        "WeChatUIA",
        {
            "send_text",
            "_paste_into",
            "_read_edit_value",
            "_compare_norm",
            "_paste_landed",
            "_has_focus",
            "_is_chat_input",
        },
        rhythm=SimpleNamespace(nap=lambda _: None, gate=lambda _: None),
        time=SimpleNamespace(sleep=lambda _: None),
        wxlog=Mock(),
        difflib=difflib,
        _STICKER_CODE=re.compile(r"\[[^\[\]]{1,10}\]"),
        CHAT_INPUT_AIDS=("chat_input_field",),
        _aid_hit=lambda aid, candidates: any(part in candidates for part in aid.lower().split(".")),
        WxParam=SimpleNamespace(SEND_CONTENT_RATIO=0.6),
        auto=SimpleNamespace(),
    )
    instance = instance_class()
    instance.focus = None
    instance.keys = []
    instance.clipboard = ""
    instance.clipboard_calls = []
    chat = Control(instance, name="+", aid="MainView.chat_input_field")
    search = Control(instance, name="搜索", aid="search")
    instance.chat = chat
    instance.search = search
    instance.ensure_window = lambda: True
    instance._chat_input = lambda: chat
    instance.current_chat = lambda: chat.Name

    def click(ctrl: Control) -> bool:
        instance.focus = ctrl
        return True

    def clipboard(text: str) -> bool:
        instance.clipboard = text
        instance.clipboard_calls.append(text)
        return True

    def keys(text: str, **kwargs: Any) -> None:
        instance.keys.append(text)
        if text == "{Ctrl}a{Delete}":
            instance.focus.value = ""
        elif text == "{Ctrl}v":
            instance.focus.value = instance.clipboard

    instance._click_ctrl = click
    instance._clip_set = clipboard
    instance.auto = instance_class.send_text.__globals__["auto"]
    instance.auto.SendKeys = keys
    return instance


def test_reply_is_not_pasted_when_search_keeps_focus() -> None:
    uia = driver()
    uia.focus = uia.search
    uia._click_ctrl = lambda _: True
    assert not uia.send_text("这段是回复")
    assert uia.keys == []
    assert uia.clipboard_calls == []
    assert uia.search.value == ""


def test_failed_input_click_cannot_clear_or_paste() -> None:
    uia = driver()
    uia.focus = uia.search
    uia._click_ctrl = lambda _: False
    assert not uia.send_text("这段是回复")
    assert uia.keys == []


def test_unreadable_input_is_not_assumed_to_match_reply() -> None:
    uia = driver()
    uia.chat.readable = False
    assert uia._paste_landed(uia.chat, "回复")[0] is False


def test_search_control_cannot_be_used_as_chat_input() -> None:
    uia = driver()
    uia._chat_input = lambda: uia.search
    assert not uia.send_text("这段是回复")
    assert uia.keys == []
    assert uia.clipboard_calls == []


def test_reply_is_not_sent_after_focus_changes_during_throttle() -> None:
    uia = driver()

    def lose_focus(_: str) -> None:
        uia.focus = uia.search

    uia.send_text.__globals__["rhythm"].gate = lose_focus
    assert not uia.send_text("这段是回复")
    assert "{Enter}" not in uia.keys
    assert uia.search.value == ""


def test_reply_is_not_pasted_after_clipboard_steals_focus() -> None:
    uia = driver()

    def lose_focus(_: str) -> None:
        uia.focus = uia.search

    uia._clip_set = lose_focus
    assert not uia.send_text("这段是回复")
    assert "{Ctrl}v" not in uia.keys
    assert uia.search.value == ""


def test_clipboard_failure_cannot_clear_existing_draft() -> None:
    uia = driver()
    uia.chat.value = "existing draft"
    uia._clip_set = lambda _: False
    assert not uia.send_text("reply")
    assert uia.keys == []
    assert uia.chat.value == "existing draft"


@pytest.mark.parametrize("result", [True, False])
def test_clipboard_fallback_respects_explicit_result(
    monkeypatch: pytest.MonkeyPatch, result: bool
) -> None:
    monkeypatch.setitem(
        sys.modules,
        "pyperclip",
        SimpleNamespace(copy=Mock(side_effect=RuntimeError("clipboard busy"))),
    )
    cls = load_methods(
        "uia_driver.py",
        "WeChatUIA",
        {"_clip_set"},
        auto=SimpleNamespace(SetClipboardText=lambda _: result),
        wxlog=Mock(),
    )
    assert cls._clip_set("reply") is result


def test_unreadable_chat_is_rejected_before_any_keyboard_action() -> None:
    uia = driver()
    uia.chat.readable = False
    assert not uia.send_text("reply")
    assert uia.keys == []
    assert uia.clipboard_calls == []


def test_text_pattern_can_verify_chat_without_value_pattern() -> None:
    uia = driver()
    uia.chat.readable = False
    uia.chat.GetTextPattern = lambda: SimpleNamespace(
        DocumentRange=SimpleNamespace(GetText=lambda _: uia.chat.value)
    )
    assert uia.send_text("reply")
    assert uia.chat.value == "reply"
    assert uia.keys.count("{Enter}") == 1


def test_expected_chat_change_cannot_paste_into_another_conversation() -> None:
    uia = driver()
    assert not uia.send_text("reply", expected_chat="other")
    assert uia.keys == []


def test_focus_read_exception_fails_closed_without_keys() -> None:
    class UnreadableFocus(Control):
        @property
        def HasKeyboardFocus(self) -> bool:  # noqa: N802
            raise RuntimeError("disconnected UIA control")

    uia = driver()
    uia.chat = UnreadableFocus(uia, name="+", aid="chat_input_field")
    uia._chat_input = lambda: uia.chat
    assert not uia.send_text("reply")
    assert uia.keys == []


@pytest.mark.parametrize(
    "kind,aid,offscreen",
    [
        ("EditControl", "search", False),
        ("EditControl", "", False),
        ("ButtonControl", "chat_input_field", False),
        ("EditControl", "chat_input_field", True),
    ],
)
def test_non_chat_or_hidden_controls_are_not_chat_inputs(
    kind: str, aid: str, offscreen: bool
) -> None:
    uia = driver()
    uia.chat.ControlTypeName = kind
    uia.chat.AutomationId = aid
    uia.chat.IsOffscreen = offscreen
    assert not uia.send_text("reply")
    assert uia.keys == []


def test_chat_locator_does_not_fall_back_to_an_arbitrary_edit() -> None:
    cls = load_methods(
        "uia_driver.py",
        "WeChatUIA",
        {"_chat_input", "_is_chat_input"},
        CHAT_INPUT_AID="chat_input_field",
        CHAT_INPUT_AIDS=("chat_input_field",),
        _aid_hit=lambda aid, candidates: any(part in candidates for part in aid.split(".")),
        _find_by=lambda win, predicate: next(
            (ctrl for ctrl in win.controls if predicate(ctrl)), None
        ),
        wxlog=Mock(),
    )
    uia = cls()
    uia.focus = None
    missing = SimpleNamespace(Exists=lambda *args: False)
    search = Control(uia, name="搜索", aid="search")
    unnamed = Control(uia, name="", aid="")
    win = SimpleNamespace(EditControl=lambda **_: missing, controls=[search, unnamed])
    assert uia._chat_input(win) is None
    chat = Control(uia, name="+", aid="MainView.chat_input_field")
    win.controls.append(chat)
    assert uia._chat_input(win) is chat


def test_empty_or_zero_size_chat_control_cannot_receive_keys() -> None:
    uia = driver()
    uia.chat.BoundingRectangle.width = lambda: 0
    assert not uia.send_text("reply")
    assert uia.keys == []


def test_readable_correctly_focused_chat_can_send_once() -> None:
    uia = driver()
    assert uia.send_text("这段是回复")
    assert uia.chat.value == "这段是回复"
    assert uia.keys.count("{Enter}") == 1
    assert uia.keys.count("{Ctrl}v") == 1
    assert uia.search.value == ""


def test_similar_but_different_reply_cannot_pass_content_check() -> None:
    uia = driver()
    uia.chat.value = "这段是上一条回复"
    assert not uia._paste_landed(uia.chat, "这段是当前回复")[0]


@pytest.mark.parametrize("verify", [True, False])
def test_safe_gui_send_does_not_fall_back_to_ocr_or_retry(verify: bool) -> None:
    response = SimpleNamespace(
        success=lambda *args, **kwargs: {"status": "成功"},
        failure=lambda message, **kwargs: {"status": "失败", "message": message, **kwargs},
    )
    gui_class = load_methods(
        "guia.py",
        "WeChatGUI",
        {"send_msg"},
        WxResponse=response,
        WxParam=SimpleNamespace(DB_VERIFY_TIMEOUT=8),
        time=SimpleNamespace(time=lambda: 0),
    )
    gui = gui_class()
    gui._send_watermark = lambda _: {"seq": 10, "username": "wxid_target", "ids": {(10, 1)}}
    uia = Mock()
    uia.current_chat.return_value = "+"
    uia.send_text.return_value = False
    gui._get_uia = lambda: uia
    gui._current_chat = "+"
    gui._last_input_box = (0, 0, 100, 100)
    gui.ensure_visible = Mock(side_effect=AssertionError("OCR fallback must not run"))
    gui.input_text = Mock(side_effect=AssertionError("coordinate input must not run"))

    result = gui.send_msg("回复", "+", verify=verify, uia_only=True)
    assert result["status"] == "失败"
    assert result["data"]["send_attempted"] is True
    assert uia.send_text.call_count == 1
    assert not uia.back_to_chat_tab.called
    assert not gui.ensure_visible.called
    assert not gui.input_text.called


def test_safe_verified_gui_send_accepts_only_new_database_confirmed_send() -> None:
    gui_class = load_methods(
        "guia.py",
        "WeChatGUI",
        {"send_msg"},
        WxResponse=SimpleNamespace(
            success=lambda *args, **_: {"status": "成功"},
            failure=lambda message, **_: {"status": "失败", "message": message},
        ),
        WxParam=SimpleNamespace(DB_VERIFY_TIMEOUT=8),
    )
    gui = gui_class()
    mark = {"seq": 10, "username": "wxid_target", "ids": {(10, 1)}}
    gui._send_watermark = lambda _: mark
    uia = Mock()
    uia.current_chat.return_value = "+"
    uia.send_text.return_value = True
    gui._get_uia = lambda: uia
    gui._wait_landed = Mock(return_value=True)
    assert gui.send_msg("reply", "+", verify=True, uia_only=True)["status"] == "成功"
    uia.send_text.assert_called_once_with("reply", expected_chat="+")
    gui._wait_landed.assert_called_once_with("reply", "+", mark)


def test_safe_verified_gui_send_refuses_missing_pre_send_watermark() -> None:
    gui_class = load_methods(
        "guia.py",
        "WeChatGUI",
        {"send_msg"},
        WxResponse=SimpleNamespace(
            failure=lambda message, **kwargs: {"status": "失败", "message": message, **kwargs}
        ),
    )
    gui = gui_class()
    gui._send_watermark = lambda _: None
    gui._get_uia = Mock(side_effect=AssertionError("No UI action before a usable watermark"))
    result = gui.send_msg("回复", "+", verify=True, uia_only=True)
    assert result["status"] == "失败"
    assert result["data"]["send_attempted"] is False
    assert not gui._get_uia.called


def test_enter_exception_is_distinguished_from_refusal_before_send() -> None:
    uia = driver()
    original = uia.auto.SendKeys

    def keys(text: str, **kwargs: Any) -> None:
        if text == "{Enter}":
            raise RuntimeError("confirmation lost after Enter")
        original(text, **kwargs)

    uia.auto.SendKeys = keys
    assert not uia.send_text("reply")
    assert uia._last_send_attempted is True
    uia._click_ctrl = lambda _: False
    assert not uia.send_text("reply")
    assert uia._last_send_attempted is False


def test_safe_gui_refusal_propagates_confirmed_no_send_attempt() -> None:
    gui_class = load_methods(
        "guia.py",
        "WeChatGUI",
        {"send_msg"},
        WxResponse=SimpleNamespace(
            failure=lambda message, **kwargs: {"status": "失败", "message": message, **kwargs}
        ),
    )
    uia = driver()
    uia._click_ctrl = lambda _: False
    gui = gui_class()
    gui._send_watermark = lambda _: {"seq": 10}
    gui._get_uia = lambda: uia
    result = gui.send_msg("reply", "+", verify=True, uia_only=True)
    assert result["data"]["send_attempted"] is False
    assert uia.keys == []


def open_chat_driver(*, click_can_focus: bool = True) -> Any:
    instance_class = load_methods(
        "uia_driver.py",
        "WeChatUIA",
        {"open_chat", "_focus_search_box"},
        rhythm=SimpleNamespace(nap=lambda _: None),
        time=SimpleNamespace(sleep=lambda _: None),
        wxlog=Mock(),
    )
    instance = instance_class()
    instance.focus = None
    instance.opened = None
    instance.search_clicks = 0
    search = Control(instance, name="搜索", aid="search")
    group = Control(instance, name="fishTest", aid="search_item_fishTest")
    instance._win = SimpleNamespace()

    def click(ctrl: Control) -> bool:
        if ctrl is search:
            instance.search_clicks += 1
            if click_can_focus:
                instance.focus = search
            return True
        instance.focus = None
        instance.opened = ctrl.Name
        return True

    def collect(keyword: str) -> list[dict[str, Any]]:
        # 微信只在搜索框有键盘焦点时才物化结果下拉框
        if instance.focus is not search:
            return []
        return [
            {"cell": group, "name": keyword, "section": None, "aid": group.AutomationId, "index": 0}
        ]

    def set_text(ctrl: Control, text: str) -> bool:
        ctrl.value = text
        return True

    instance.ensure_window = lambda: True
    instance.back_to_chat_tab = lambda: True
    instance._search_box = lambda win, expand=False: search
    instance._resolve_search_keyword = lambda keyword: [keyword]
    instance._set_text = set_text
    instance._collect_results = collect
    instance._click_ctrl = click
    instance.current_chat = lambda: instance.opened
    return instance


def test_open_chat_focuses_unfocused_search_box_before_reading_results() -> None:
    uia = open_chat_driver()
    assert uia.open_chat("fishTest") is True
    assert uia.search_clicks == 1
    assert uia.opened == "fishTest"


def test_open_chat_does_not_click_search_box_that_already_has_focus() -> None:
    uia = open_chat_driver()
    uia.focus = uia._search_box(None)
    assert uia.open_chat("fishTest") is True
    assert uia.search_clicks == 0


def test_open_chat_fails_when_search_box_never_takes_focus() -> None:
    uia = open_chat_driver(click_can_focus=False)
    assert uia.open_chat("fishTest") is False
    assert uia.opened is None
