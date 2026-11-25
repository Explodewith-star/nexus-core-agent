from __future__ import annotations
import __future__

import ast
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.media import DeferredMediaError, ImageEventMapper
from nexus_channel_wechat.media_codec import ImageDecodeError
from nexus_channel_wechat.messages import RawMessage
from nexus_channel_wechat.sink import HttpSink
from nexus_channel_wechat.source import WechatDbSource

CONFIG = ChannelConfig(
    vision_enabled=True,
    internal_api_token="x" * 32,
    self_wxid="wxid_self",
    whitelist=("wxid_peer",),
)
RAW = RawMessage(
    chat_id="wxid_peer",
    chat_name="peer",
    is_group=False,
    sender_id="wxid_peer",
    sender_name="peer",
    local_id=7,
    create_time=1793500000,
    msg_type="图片",
    source_shard="message_2.db",
)
PART: dict[str, Any] = {
    "type": "image",
    "media_ref": "image:" + "a" * 64,
    "mime_type": "image/png",
    "width": 32,
    "height": 16,
}


def test_enabled_mapper_uploads_scoped_bytes_and_emits_image_part() -> None:
    read = Mock(return_value=(b"synthetic",))
    upload = Mock(return_value=PART)
    event = ImageEventMapper(config=CONFIG, read=read, upload=upload)(RAW)
    assert event["content_parts"] == [PART]
    assert upload.call_args.args[0]["message"]["message_id"] == "wxid_peer:7"
    assert upload.call_args.args[1] == b"synthetic"
    assert "synthetic" not in str(event)


@pytest.mark.parametrize(
    "raw",
    [
        RAW,
        replace(RAW, msg_type="动画表情"),
    ],
)
def test_failed_or_unsupported_image_preserves_message_and_explicit_failure(
    raw: RawMessage,
) -> None:
    read = Mock(side_effect=ValueError("not-local"))
    upload = Mock()
    event = ImageEventMapper(config=CONFIG, read=read, upload=upload)(raw)
    assert event["message"]["message_id"] == "wxid_peer:7"
    assert event["content_parts"][0]["event"] == "media.image_unavailable"
    upload.assert_not_called()


def test_missing_local_image_can_be_deferred_without_unavailable_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    read = Mock(side_effect=ImageDecodeError("image_not_available_locally"))
    upload = Mock()
    mapper = ImageEventMapper(
        config=CONFIG,
        read=read,
        upload=upload,
        defer_missing_local=True,
    )

    with pytest.raises(DeferredMediaError) as caught:
        mapper(RAW)

    assert caught.value.code == "image_not_available_locally"
    assert caught.value.fallback_event["message"]["message_id"] == "wxid_peer:7"
    assert "image.unavailable" not in caplog.text
    upload.assert_not_called()


@pytest.mark.parametrize(
    "config,raw",
    [
        (replace(CONFIG, vision_enabled=False), RAW),
        (CONFIG, replace(RAW, sender_id="wxid_self")),
        (CONFIG, replace(RAW, msg_type="文本", text="hello")),
    ],
)
def test_disabled_text_or_self_images_do_not_trigger_media_io(
    config: ChannelConfig,
    raw: RawMessage,
) -> None:
    read, upload = Mock(), Mock()
    ImageEventMapper(config=config, read=read, upload=upload)(raw)
    read.assert_not_called()
    upload.assert_not_called()


def test_disabled_vision_marks_image_unavailable_without_media_io(
    caplog: pytest.LogCaptureFixture,
) -> None:
    read, upload = Mock(), Mock()
    event = ImageEventMapper(
        config=replace(CONFIG, vision_enabled=False), read=read, upload=upload
    )(RAW)

    assert event["content_parts"] == [
        {
            "type": "system",
            "event": "media.image_unavailable",
            "text": "图片识别目前未启用；这条消息只包含图片标记，没有图片内容。",
        },
        {"type": "text", "text": "[图片读取失败]"},
    ]
    assert "code=vision_disabled" in caplog.text
    read.assert_not_called()
    upload.assert_not_called()


@pytest.mark.parametrize("enabled", [False, True])
def test_native_sticker_is_explicitly_not_visual_content(enabled: bool) -> None:
    read, upload = Mock(), Mock()
    event = ImageEventMapper(
        config=replace(CONFIG, vision_enabled=enabled), read=read, upload=upload
    )(replace(RAW, msg_type="动画表情"))

    assert event["content_parts"][0]["event"] == "media.image_unavailable"
    assert "原生表情标记" in event["content_parts"][0]["text"]
    assert "[表情]" not in str(event["content_parts"])
    read.assert_not_called()
    upload.assert_not_called()


def test_native_sticker_upload_is_marked_for_visual_interpretation() -> None:
    read, read_sticker = Mock(), Mock(return_value=(b"synthetic-sticker",))
    upload = Mock(return_value=PART)
    mapper = ImageEventMapper(
        config=CONFIG,
        read=read,
        read_sticker=read_sticker,
        upload=upload,
    )

    event = mapper(replace(RAW, msg_type="动画表情"))

    assert event["content_parts"] == [{**PART, "is_sticker": True}]
    read.assert_not_called()
    read_sticker.assert_called_once()
    assert upload.call_args.args[1] == b"synthetic-sticker"


def test_native_sticker_carries_the_wechat_md5() -> None:
    """只带 ``image:<hash>`` 不够：她见过的图必须能和微信侧那张对上，否则发不出去。"""
    md5 = "34bf3a4fb091e3df11d7346aef56cd61"
    read_sticker = Mock(return_value=(b"synthetic-sticker",))
    upload = Mock(return_value=PART)
    mapper = ImageEventMapper(
        config=CONFIG,
        read=Mock(),
        read_sticker=read_sticker,
        upload=upload,
    )

    event = mapper(
        replace(
            RAW,
            msg_type="动画表情",
            text=f'<msg><emoji md5="{md5}" cdnurl="x"/></msg>',
            raw_content=f'<msg><emoji md5="{md5}" cdnurl="x"/></msg>',
        )
    )

    assert event["content_parts"] == [{**PART, "is_sticker": True, "sticker_md5": md5}]


def test_sticker_without_an_md5_still_reports_the_part() -> None:
    """正文里没有 md5 只说明"这次认不出是哪张"，图本身照样要交给模型看。"""
    upload = Mock(return_value=PART)
    mapper = ImageEventMapper(
        config=CONFIG,
        read=Mock(),
        read_sticker=Mock(return_value=(b"synthetic-sticker",)),
        upload=upload,
    )

    event = mapper(replace(RAW, msg_type="动画表情", text="[表情]", raw_content="[表情]"))

    assert event["content_parts"] == [{**PART, "is_sticker": True}]


def test_animation_frames_become_one_part_per_frame() -> None:
    read = Mock(return_value=(b"frame-0", b"frame-1"))
    upload = Mock(side_effect=[PART, {**PART, "media_ref": "image:" + "b" * 64}])
    event = ImageEventMapper(config=CONFIG, read=read, upload=upload)(RAW)

    assert [part["media_ref"] for part in event["content_parts"]] == [
        PART["media_ref"],
        "image:" + "b" * 64,
    ]
    assert [call.args[1] for call in upload.call_args_list] == [b"frame-0", b"frame-1"]


def test_one_failed_frame_keeps_the_frames_that_uploaded() -> None:
    """一帧传失败不能连累同一条动图已传上去的帧——否则又是"整条读不到"。"""
    read = Mock(return_value=(b"frame-0", b"frame-1"))
    upload = Mock(side_effect=[PART, httpx.HTTPError("boom")])
    event = ImageEventMapper(config=CONFIG, read=read, upload=upload)(RAW)

    assert event["content_parts"] == [PART]


def test_image_from_non_allowlisted_chat_is_never_read_or_uploaded() -> None:
    read, upload = Mock(), Mock()
    event = ImageEventMapper(config=CONFIG, read=read, upload=upload)(
        replace(RAW, chat_id="other-chat")
    )

    assert event["content_parts"][0]["event"] == "media.image_unavailable"
    assert "未获准" in event["content_parts"][0]["text"]
    read.assert_not_called()
    upload.assert_not_called()


def test_vision_startup_fails_closed_without_media_chat_scope(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from nexus_channel_wechat import __main__ as channel

    monkeypatch.setenv("NEXUS_CHANNEL_SOURCE", "wechat")
    opened = Mock()
    monkeypatch.setattr(WechatDbSource, "open", opened)
    config = replace(CONFIG, whitelist=(), media_key_file="synthetic.dpapi")
    channel._build_source(config)
    assert "media_vision_scope_unconfigured" in caplog.text
    opened.assert_called_once()
    assert opened.call_args.kwargs["image_reader"] is None


def test_test_chat_must_also_be_in_media_allowlist(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from nexus_channel_wechat import __main__ as channel

    monkeypatch.setenv("NEXUS_CHANNEL_SOURCE", "wechat")
    opened = Mock()
    monkeypatch.setattr(WechatDbSource, "open", opened)
    config = replace(CONFIG, test_chat_id="not-allowlisted")
    channel._build_source(config)
    assert "media_test_chat_not_allowlisted" in caplog.text
    opened.assert_called_once()
    assert opened.call_args.kwargs["image_reader"] is None


def test_platform_upload_http_error_has_actionable_code(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """可操作的技术码不能丢，但也不该发给聊天对象。

    2026-11-10 去人机味时把用户可见文案从
    「图片上传被平台拒绝（HTTP 401），请检查平台媒体配置。」改成了口语——
    那句话是写给维护者的。可操作性挪到日志：``code=image_upload_http_401``
    必须还在，排查时照常能定位。
    """
    response = httpx.Response(401, request=httpx.Request("POST", "http://test"))
    upload = Mock(
        side_effect=httpx.HTTPStatusError(
            "unauthorized", request=response.request, response=response
        )
    )
    event = ImageEventMapper(config=CONFIG, read=lambda _: (b"synthetic",), upload=upload)(RAW)

    text = event["content_parts"][0]["text"]
    assert "先用文字" in text
    assert "HTTP 401" not in text
    assert "image_upload_http_401" in caplog.text


def test_source_without_key_provider_never_uses_vendor_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nexus_channel_wechat import source

    loader = Mock(side_effect=AssertionError("media must not initialize vendor"))
    monkeypatch.setattr(source, "load_wechatauto", loader)
    db = Mock()
    with pytest.raises(ValueError, match="media_keys_unconfigured"):
        WechatDbSource(db).read_local_image(RAW)
    loader.assert_not_called()
    db.assert_not_called()


def test_source_refuses_ambiguous_shard_before_vendor_loading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nexus_channel_wechat import source

    loader = Mock()
    monkeypatch.setattr(source, "load_wechatauto", loader)
    with pytest.raises(ValueError, match="image_shard_missing"):
        WechatDbSource(Mock()).read_local_image(replace(RAW, source_shard=""))
    loader.assert_not_called()


def test_uploader_sends_binary_and_scope_not_a_local_path() -> None:
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200, json={key: value for key, value in PART.items() if key != "type"}
        )

    client = httpx.Client(transport=httpx.MockTransport(respond))
    sink = HttpSink("http://test", client=client, internal_api_token="x" * 32)
    mapper = ImageEventMapper(
        config=CONFIG, read=lambda raw: (b"synthetic",), upload=sink.upload_image
    )
    assert mapper(RAW)["content_parts"] == [PART]
    assert calls[0].url.path == "/internal/media/images"
    assert calls[0].url.params["message_id"] == "wxid_peer:7"
    assert calls[0].content == b"synthetic"
    assert calls[0].headers["content-type"] == "application/octet-stream"


def test_vendor_local_only_key_resolution_cannot_scan_or_read_process_config() -> None:
    path = Path(__file__).parents[1] / "vendor" / "wechatauto" / "media.py"
    parsed = ast.parse(path.read_text(encoding="utf-8"))
    original = next(
        node
        for node in parsed.body
        if isinstance(node, ast.ClassDef) and node.name == "MediaDownloader"
    )
    methods: list[ast.stmt] = [
        node
        for node in original.body
        if isinstance(node, ast.FunctionDef)
        and node.name in {"_derive_cfg_key", "_resolve_aes_key"}
    ]
    module = ast.Module(
        body=[
            ast.ClassDef(
                name="Downloader",
                bases=[],
                keywords=[],
                body=methods,
                decorator_list=[],
                type_params=[],
            )
        ],
        type_ignores=[],
    )
    ast.fix_missing_locations(module)
    namespace: dict[str, Any] = {}
    exec(  # noqa: S102 - trusted vendor AST, without initializing WeChat
        compile(module, str(path), "exec", flags=__future__.annotations.compiler_flag), namespace
    )
    reader = namespace["Downloader"]()
    reader._local_only = True
    reader._cfg_dword = None
    reader._image_key = None
    reader.db = Mock()
    reader._load_persisted_key = Mock(return_value=None)
    reader._scan_aes_key = Mock(side_effect=AssertionError("must not scan"))
    assert reader._resolve_aes_key() is None
    reader._scan_aes_key.assert_not_called()
    reader.db.assert_not_called()
