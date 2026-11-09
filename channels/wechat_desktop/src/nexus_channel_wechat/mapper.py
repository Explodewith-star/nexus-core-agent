"""RawMessage → CanonicalEvent 的映射。

三个关键约定：

* ``idempotency_key`` 与 ``event_id`` 由 ``渠道实例 + 会话 + 本地序号``
  确定性地生成，因此**同一条微信消息重复上报会产生同一个键**，平台侧即可去重；
* 通道层不做内容理解（不判断是否低信息量、不做语义抽取），只做格式转换；
* ``type 49`` 的 appmsg 会被解析成 ``quote`` / ``system`` 结构，
  而不是把整段 XML 当普通文本塞进去。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from nexus_channel_wechat.appmsg import APPMSG_TYPES, ParsedAppMsg, parse_appmsg
from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.messages import RawMessage

#: 非文本消息的占位（真实媒体下载属于 P3-R2）
_PLACEHOLDERS: dict[str, str] = {
    "image": "[图片]",
    "图片": "[图片]",
    "voice": "[语音]",
    "语音": "[语音]",
    "video": "[视频]",
    "视频": "[视频]",
    "file": "[文件]",
    "文件/链接/卡片": "[链接]",
    "位置": "[位置]",
    "emoji": "[表情]",
    "动画表情": "[表情]",
    "system": "[系统消息]",
    "系统消息": "[系统消息]",
    "音视频通话": "[通话]",
    "红包": "[红包]",
}

#: 需要尝试 appmsg 解析的类型（判据只有一处：`appmsg.APPMSG_TYPES`）
_APPMSG_TYPES = APPMSG_TYPES


def message_key(config: ChannelConfig, raw: RawMessage) -> str:
    return f"{config.channel_instance_id}:{raw.chat_id}:{raw.local_id}"


def to_canonical_event(raw: RawMessage, *, config: ChannelConfig) -> dict[str, Any]:
    """转换成 ``canonical-event`` 契约结构。"""
    key = message_key(config, raw)
    appmsg = _parse(raw)

    scope: dict[str, Any] = {"tenant_id": config.tenant_id}
    if config.workspace_id:
        scope["workspace_id"] = config.workspace_id

    sender_id = raw.sender_id or (appmsg.pat.from_channel_user_id if appmsg and appmsg.pat else "")
    sender: dict[str, Any] = {"channel_user_id": sender_id or "unknown"}
    if raw.sender_name:
        sender["display_name"] = raw.sender_name
    if config.self_wxid and sender_id == config.self_wxid:
        # 契约字段，此前一直没填。平台侧的自动回复桥接需要靠它（或等价的
        # 自身身份配置）排除"Agent 自己刚说出去的话"，否则会自问自答。
        sender["is_self"] = True

    mentions: list[dict[str, Any]] = [
        {"kind": "all" if user == "notify@all" else "user", "channel_user_id": user}
        for user in dict.fromkeys(raw.mentioned_user_ids)
    ]
    if raw.mentions_me and config.self_wxid and config.self_wxid not in raw.mentioned_user_ids:
        mentions.append({"kind": "user", "channel_user_id": config.self_wxid})
    if (
        _patted_me(appmsg, config)
        and config.self_wxid
        and not any(item["channel_user_id"] == config.self_wxid for item in mentions)
    ):
        # 拍一拍也要表达"指向她"。**不能往 ``system`` 段里加字段**：契约对
        # SystemPart 是 additionalProperties=false，加字段会让事件校验直接失败
        # （实测就这么炸过一次）。而 `mentions` 本来就是"这条消息指谁"的位置，
        # 语义正好，也不用改跨语言契约。
        mentions.append({"kind": "user", "channel_user_id": config.self_wxid})

    quotes_agent = raw.quotes_me or _is_quote_of_agent(appmsg, config)

    event: dict[str, Any] = {
        "schema_version": "1.0",
        "event_id": key,
        "event_type": "message.created",
        "occurred_at": _iso(raw.create_time, config.timezone),
        "scope": scope,
        "channel": {
            "channel_type": "wechat_desktop",
            "channel_instance_id": config.channel_instance_id,
            "adapter_name": "wechat-desktop",
            "adapter_version": config.adapter_version,
        },
        "conversation": {
            "conversation_id": raw.chat_id,
            "kind": "group" if raw.is_group else "direct",
            "title": raw.chat_name or raw.chat_id,
        },
        "message": {
            "message_id": f"{raw.chat_id}:{raw.local_id}",
            "channel_sequence": raw.local_id,
        },
        "sender": sender,
        "content_parts": _content_parts(raw, appmsg, config),
        "idempotency_key": key,
    }
    if mentions:
        event["mentions"] = mentions
    if quotes_agent:
        event["ext"] = {"quotes_agent": True}
    if appmsg is not None and appmsg.quote is not None:
        event.setdefault("ext", {})["quoted_message_id_unavailable"] = True
    return event


# ---------------------------------------------------------------------- 内部


def _parse(raw: RawMessage) -> ParsedAppMsg | None:
    if raw.msg_type not in _APPMSG_TYPES:
        return None
    return parse_appmsg(raw.raw_content or raw.text, sender_channel_user_id=raw.sender_id)


def _is_quote_of_agent(appmsg: ParsedAppMsg | None, config: ChannelConfig) -> bool:
    if appmsg is None or appmsg.quote is None or not config.self_wxid:
        return False
    return appmsg.quote.sender_channel_user_id == config.self_wxid


def _content_parts(
    raw: RawMessage, appmsg: ParsedAppMsg | None, config: ChannelConfig
) -> list[dict[str, Any]]:
    if appmsg is not None:
        if appmsg.quote is not None:
            return _quote_parts(appmsg)
        if appmsg.pat is not None:
            return _pat_parts(appmsg, config)

    text = raw.text.strip()
    if raw.msg_type in _PLACEHOLDERS and text.startswith("<"):
        # 表情/卡片/位置这类消息的正文是 XML，直接透传会让模型读到
        # ``<msg><emoji fromusername=...``；有占位符时以占位符为准。
        text = ""
    text = text or _PLACEHOLDERS.get(raw.msg_type, "")
    return [{"type": "text", "text": text}]


def _quote_parts(appmsg: ParsedAppMsg) -> list[dict[str, Any]]:
    """引用回复：quote 段 + 回复正文。

    微信桌面通道的 refermsg 不提供原消息 ID，因此只带被引用文本与发起人；
    契约允许 ``quoted_message_id`` 缺省（见 canonical-event.schema.json）。

    **被引用的是图片/语音时必须说清是哪种**：以前一律写 ``[非文本]``，
    模型只知道"引用了某段非文字"，既不能看图也接不上话。现在按被引用内容的
    类型写成 ``[引用了一张图片]`` / ``[引用了一条语音]``——同时 ``QuoteInfo``
    会带上被引用消息的 ``server_id``，为后续"真的把那图/那条语音读出来"留好接口。
    """
    quote = appmsg.quote
    if quote is None:
        return [{"type": "text", "text": appmsg.title or "[引用消息]"}]
    kind = quote.media_kind
    quoted_text = f"[引用了一个{kind}]" if kind else quote.content
    parts: list[dict[str, Any]] = [
        {
            "type": "quote",
            "quoted_text": quoted_text,
            "quoted_sender_id": quote.sender_channel_user_id,
        }
    ]
    if appmsg.title:
        parts.append({"type": "text", "text": appmsg.title})
    return parts


def _pat_parts(appmsg: ParsedAppMsg, config: ChannelConfig) -> list[dict[str, Any]]:
    """拍一拍。

    **``system`` 段只放契约允许的字段**（type / event / text）：SystemPart 是
    additionalProperties=false，往里塞标记会让事件校验直接失败。
    "拍的是她"这件事通过顶层的 ``mentions`` 表达（见 ``to_canonical_event``），
    平台侧判断"这是不是拍一拍"则只看 ``event == "message.patted"``。
    """
    pat = appmsg.pat
    if pat is None:
        return [{"type": "text", "text": appmsg.title or "[拍一拍]"}]
    patted_me = _patted_me(appmsg, config)
    return [
        {
            "type": "system",
            "event": "message.patted",
            "text": appmsg.title or "[拍一拍]",
        },
        {
            "type": "text",
            "text": "有人拍了拍你" if patted_me else (appmsg.title or "[拍一拍]"),
        },
    ]


def _patted_me(appmsg: ParsedAppMsg | None, config: ChannelConfig) -> bool:
    """这次拍一拍的目标是不是 Agent 自己。"""
    if appmsg is None or appmsg.pat is None or not config.self_wxid:
        return False
    return appmsg.pat.patted_channel_user_id == config.self_wxid


def _iso(epoch_seconds: int, tz_name: str) -> str:
    moment = datetime.fromtimestamp(epoch_seconds, tz=UTC)
    return moment.astimezone(ZoneInfo(tz_name)).isoformat()
