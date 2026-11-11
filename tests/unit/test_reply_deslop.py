"""出站整形（去人机味）的单元测试。

样本全部来自 2026-11-09～10 的真机回复，每一条都是用户实际看到过的话。
这些规则是确定性的，所以这里可以断言到字符——Prompt 层的效果只能靠
评估集，代码层的效果必须靠这种测试锁住。
"""

from __future__ import annotations

import json

from nexus.modules.conversation.application.reply import _deslop, _parse


def _reply(text: str, **extra: object) -> str:
    payload = {"should_send": True, "reply": text, "reason": "test", **extra}
    return json.dumps(payload, ensure_ascii=False)


def test_meta_self_justification_is_dropped() -> None:
    """用户当场说「像人机」之后模型回的那句自证，必须消失。

    原话（11-10 08:47）：「行行，被你抓到口癖了。这牛双拳一举火都烧起来了，
    我服，这总不像人机了吧」——这句话本身就是最像机器的一条。
    """
    parsed = _parse(
        _reply("行行，被你抓到口癖了。这牛双拳一举火都烧起来了，我服，这总不像人机了吧"),
        max_chars=200,
    )

    assert parsed is not None
    assert "人机" not in parsed.text
    assert "口癖" not in parsed.text
    # 只丢自证的小句，前面的正经内容一个字不动。
    assert parsed.text == "行行，这牛双拳一举火都烧起来了，我服"


def test_engineering_voice_becomes_plain_speech() -> None:
    assert _deslop("图我这边没加载出来，就一个框") == "图我这没显示出来，就一个框"
    assert _deslop("我这边还是没收到内容") == "我这还是没看到内容"
    assert _deslop("语音我这边听不到内容") == "语音我这听不到内容"


def test_chinese_punctuation_is_normalised() -> None:
    assert _deslop("这光打得「挺有戏」") == '这光打得"挺有戏"'
    assert _deslop("我喜欢这个、但也一般") == "我喜欢这个，但也一般"
    # 句尾句号不归代码管（Prompt 里已有规则）；这里只确认它没被误删。
    assert _deslop("行吧。") == "行吧。"


def test_array_shell_becomes_parts() -> None:
    """模型偶尔把 parts 写进 reply，原样发出去就是一句带方括号的话。"""
    parsed = _parse(_reply("['这啥啊', '看着挺有意思']"), max_chars=200)

    assert parsed is not None
    assert parsed.parts == ("这啥啊", "看着挺有意思")


def test_normal_reply_is_untouched() -> None:
    """回归：正常的话一个字都不能动。"""
    for text in (
        "这牛吃面甩头甩得跟偶像剧似的",
        "鲸鱼娘最正经，肥鱼是你们图省事喊的外号，我不拦着",
        "哈哈哈哈这蒲公英一吹，直接把自己脸糊没了",
        "醒着呢，这个点问我醒没醒，你那边是加班还是睡不着",
        "哦哦看到了，胡迪这咧嘴一笑，阴间得挺标准",
    ):
        assert _deslop(text) == text


def test_parts_are_scrubbed_with_the_text() -> None:
    """只洗 reply 不洗 parts，实际发出去的还是原话——这条守的就是这个。"""
    payload = json.dumps(
        {
            "should_send": True,
            "reply": "图我这没显示出来。这啥啊",
            "parts": ["图我这边没加载出来", "这啥啊"],
            "reason": "test",
        },
        ensure_ascii=False,
    )

    parsed = _parse(payload, max_chars=200)

    assert parsed is not None
    assert parsed.parts == ("图我这没显示出来", "这啥啊")


def test_empty_after_scrub_falls_back_to_original() -> None:
    """整条都是元评论时会被删空；宁可发一句别扭的话，也不能哑火。"""
    parsed = _parse(_reply("这总不像人机了吧"), max_chars=200)

    assert parsed is not None
    assert parsed.suppressed is False
    assert parsed.text
