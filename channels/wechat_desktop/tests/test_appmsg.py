"""appmsg 解析测试。

fixture 全部按 wechatauto 实现推导合成（见 appmsg.py 顶部注释）。
真实样本到手后在此追加用例，不改解析器设计。
"""

from __future__ import annotations

import pytest

from nexus_channel_wechat.appmsg import (
    AppMsgSubType,
    parse_appmsg,
    strip_group_prefix,
)

QUOTE_XML = """<appmsg appid="" sdkver="0">
  <title>已经恢复了，是磁盘满了</title>
  <des></des>
  <type>57</type>
  <refermsg>
    <type>1</type>
    <chatusr>wxid_abc123</chatusr>
    <displayname>小明</displayname>
    <content>今天服务器又挂了</content>
  </refermsg>
  <url></url>
  <fromusername>wxid_bot</fromusername>
</appmsg>"""

PAT_XML = """<appmsg appid="" sdkver="0">
  <title>"老张" 拍了拍 "大肥鱼"</title>
  <type>62</type>
  <patinfo>
    <fromusername>wxid_zhang</fromusername>
    <pattedusername>wxid_bot</pattedusername>
    <pattemplate>拍了拍我</pattemplate>
  </patinfo>
</appmsg>"""

LINK_XML = """<appmsg appid="" sdkver="0">
  <title>一篇文章</title>
  <des>摘要内容</des>
  <type>5</type>
  <url>https://example.com/a</url>
</appmsg>"""


# --------------------------------------------------------------------- 群前缀


def test_strips_known_sender_prefix() -> None:
    body = "wxid_abc123:\n<appmsg><type>57</type></appmsg>"

    assert strip_group_prefix(body, "wxid_abc123").startswith("<appmsg>")


def test_strips_unknown_sender_prefix_when_xml_follows() -> None:
    body = "wxid_someone:\n<appmsg><type>62</type></appmsg>"

    assert strip_group_prefix(body).startswith("<appmsg>")


def test_does_not_strip_plain_text_colon() -> None:
    body = "时间: 2026-10-30"

    assert strip_group_prefix(body) == body


def test_empty_content_yields_empty_string() -> None:
    assert strip_group_prefix("") == ""


# --------------------------------------------------------------------- 引用回复


def test_quote_is_parsed() -> None:
    parsed = parse_appmsg(QUOTE_XML)

    assert parsed is not None
    assert parsed.subtype == AppMsgSubType.QUOTE
    assert parsed.is_quote is True
    assert parsed.title == "已经恢复了，是磁盘满了"
    assert parsed.quote is not None
    assert parsed.quote.sender_channel_user_id == "wxid_abc123"
    assert parsed.quote.sender_display_name == "小明"
    assert parsed.quote.content == "今天服务器又挂了"
    assert parsed.quote.is_non_text is False


def test_quote_with_group_prefix_is_parsed() -> None:
    parsed = parse_appmsg("wxid_abc123:\n" + QUOTE_XML, sender_channel_user_id="wxid_abc123")

    assert parsed is not None
    assert parsed.is_quote is True


def test_quote_of_non_text_is_flagged() -> None:
    xml = """<appmsg><type>57</type><title>这是啥</title>
    <refermsg><type>3</type><svrid>3712871075656526826</svrid>
    <content>&lt;msg&gt;&lt;img /&gt;&lt;/msg&gt;</content>
    <chatusr>wxid_x</chatusr><displayname>某人</displayname></refermsg></appmsg>"""

    parsed = parse_appmsg(xml)

    assert parsed is not None
    assert parsed.quote is not None
    assert parsed.quote.is_non_text is True
    # 光知道"非文本"没用：必须知道是图片还是语音，模型才接得上话。
    assert parsed.quote.media_kind == "图片"
    assert parsed.quote.msg_type == 3
    # svrid 是唯一能反查本地那条消息的线索，refermsg 里没有 local_id。
    assert parsed.quote.server_id == "3712871075656526826"


@pytest.mark.parametrize(
    ("content", "msg_type", "kind"),
    [
        ('&lt;msg&gt;&lt;voicemsg voicelength="2000"/&gt;&lt;/msg&gt;', "34", "语音"),
        ("&lt;msg&gt;&lt;videomsg/&gt;&lt;/msg&gt;", "43", "视频"),
        ('&lt;msg&gt;&lt;emoji md5="' + "a" * 32 + '"/&gt;&lt;/msg&gt;', "47", "表情"),
        ("只是文本", "1", ""),
    ],
)
def test_quoted_media_kind_is_derived_from_content_or_type(
    content: str, msg_type: str, kind: str
) -> None:
    xml = (
        f"<appmsg><type>57</type><title>看这个</title><refermsg><type>{msg_type}</type>"
        f"<content>{content}</content><chatusr>wxid_x</chatusr>"
        "<displayname>某人</displayname></refermsg></appmsg>"
    )

    parsed = parse_appmsg(xml)

    assert parsed is not None and parsed.quote is not None
    assert parsed.quote.media_kind == kind


def test_entities_are_unescaped() -> None:
    xml = """<appmsg><type>57</type><title>A &amp; B</title>
    <refermsg><content>&lt;b&gt;x&lt;/b&gt;</content>
    <chatusr>wxid_x</chatusr><displayname>名</displayname></refermsg></appmsg>"""

    parsed = parse_appmsg(xml)

    assert parsed is not None
    assert parsed.title == "A & B"


def test_cdata_title_is_supported() -> None:
    xml = """<appmsg><type>57</type><title><![CDATA[带 <标签> 的标题]]></title>
    <refermsg><content>原文</content><chatusr>w</chatusr><displayname>d</displayname></refermsg></appmsg>"""

    parsed = parse_appmsg(xml)

    assert parsed is not None
    assert "带" in parsed.title


# --------------------------------------------------------------------- 拍一拍


def test_pat_is_parsed() -> None:
    parsed = parse_appmsg(PAT_XML)

    assert parsed is not None
    assert parsed.subtype == AppMsgSubType.PAT
    assert parsed.is_pat is True
    assert parsed.pat is not None
    assert parsed.pat.from_channel_user_id == "wxid_zhang"
    assert parsed.pat.patted_channel_user_id == "wxid_bot"
    assert "拍了拍" in parsed.pat.title


def test_pat_and_quote_are_mutually_exclusive() -> None:
    pat = parse_appmsg(PAT_XML)
    quote = parse_appmsg(QUOTE_XML)

    assert pat is not None and pat.quote is None
    assert quote is not None and quote.pat is None


# --------------------------------------------------------------------- 其他子类型


def test_link_is_parsed() -> None:
    parsed = parse_appmsg(LINK_XML)

    assert parsed is not None
    assert parsed.subtype == AppMsgSubType.LINK
    assert parsed.title == "一篇文章"
    assert parsed.description == "摘要内容"
    assert parsed.url == "https://example.com/a"


def test_unknown_subtype_is_preserved_as_int() -> None:
    parsed = parse_appmsg("<appmsg><type>9999</type><title>未知</title></appmsg>")

    assert parsed is not None
    assert isinstance(parsed.subtype, int)
    assert parsed.subtype == 9999


# --------------------------------------------------------------------- 回退路径


def test_bare_ampersand_falls_back_to_regex() -> None:
    """未转义的 & 会让 ElementTree 失败，回退路径必须仍能解析。"""
    broken = """<appmsg><type>57</type><title>A & B</title>
    <refermsg><content>原文 & 更多</content>
    <chatusr>wxid_x</chatusr><displayname>名</displayname></refermsg></appmsg>"""

    parsed = parse_appmsg(broken)

    assert parsed is not None
    assert parsed.is_quote is True
    assert "&" in parsed.title


def test_truncated_xml_falls_back() -> None:
    """截断的 XML 不崩溃；能提取到什么就提取什么，缺失字段保持为空。"""
    truncated = "<appmsg><type>62</type><title>拍一拍</title>"

    parsed = parse_appmsg(truncated)

    assert parsed is not None
    assert parsed.subtype == AppMsgSubType.PAT
    assert parsed.title == "拍一拍"
    # 没有 patinfo 就不伪造 PatInfo——否则上层会以为拿到了完整信息
    assert parsed.pat is None


# --------------------------------------------------------------------- 非 appmsg


def test_plain_text_returns_none() -> None:
    assert parse_appmsg("普通文本消息") is None


def test_empty_returns_none() -> None:
    assert parse_appmsg("") is None


def test_appmsg_without_type_returns_none() -> None:
    assert parse_appmsg("<appmsg><title>x</title></appmsg>") is None


@pytest.mark.parametrize(
    ("content", "md5", "created"),
    [
        # 实测 :599 —— 动图的 refermsg content 根本不是 XML。
        (
            "wxid_zmc0nknlz49h22:1794223851603:0:943ebaae79b8857b12d986c2527bbe32::0",
            "943ebaae79b8857b12d986c2527bbe32",
            1794223851,
        ),
        # 实测 :595 —— 同一个账号引用的另一条动图（flag=1）。
        (
            "wxid_zmc0nknlz49h22:1794223498475:1:1ca7c69ca800881cbede70efab81f95d::0",
            "1ca7c69ca800881cbede70efab81f95d",
            1794223498,
        ),
    ],
)
def test_sticker_quote_reference_is_not_xml(content: str, md5: str, created: int) -> None:
    """回归：动图引用的 content 是 `wxid:毫秒:flag:md5::len`，按 XML 判断会当成文字。

    症状是模型读到 `wxid_…:1794223851603:0:943eb…::0` 这一整串，
    既看不出是表情，也读不到图。
    """
    xml = (
        f"<appmsg><type>57</type><title>这个呢</title><refermsg><type>47</type>"
        f"<content>{content}</content><chatusr>wxid_x</chatusr>"
        "<displayname>某人</displayname></refermsg></appmsg>"
    )

    parsed = parse_appmsg(xml)

    assert parsed is not None and parsed.quote is not None
    assert parsed.quote.is_non_text is True
    assert parsed.quote.media_kind == "表情"
    assert parsed.quote.sticker_md5 == md5
    assert parsed.quote.sticker_reference == (md5, created)


def test_plain_text_quote_is_never_a_sticker_reference() -> None:
    xml = (
        "<appmsg><type>57</type><title>嗯</title><refermsg><type>1</type>"
        "<content>时间是 10:30:45 你说的</content><chatusr>wxid_x</chatusr>"
        "<displayname>某人</displayname></refermsg></appmsg>"
    )

    parsed = parse_appmsg(xml)

    assert parsed is not None and parsed.quote is not None
    assert parsed.quote.sticker_md5 == ""
    assert parsed.quote.media_kind == ""
