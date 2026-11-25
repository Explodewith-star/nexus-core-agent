from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

import structlog

from nexus.modules.conversation.application.ports import HistoryMessage, PendingMessage
from nexus.shared.application.llm import LlmImage
from nexus.shared.application.media import ImageScope, ImageStore, MediaError

_FOLLOW_UP = re.compile(r"图|照片|表情|梗|什么意思|看懂|这是啥")
_UNAVAILABLE = "这张图片我这边没读到，可以再发一次，或者直接用文字告诉我图里是什么。"

#: **对用户说的**那句话。刻意与通道塞进 ``system`` 段的审计文本分开。
#:
#: 2026-11-24 事故：通道把「此会话未获准进行图片识别；图片不会发送到模型」
#: 写进 ``system`` 段，而平台直接拿这段原文当 ``forced_reply`` 发出去——
#: 她在群里说了两次内部实现，还提到"模型"。审计文本是给日志和抽取器看的，
#: 不该变成台词。
IMAGE_UNAVAILABLE_REPLY = "这张图我这边打不开，你直接说给我听吧"

#: 同一会话里重复提示的最小间隔。用户连发四张图时，这句话说一遍就够。
IMAGE_NOTICE_GAP = timedelta(hours=6)
#: 「她当时看到了什么」的字数上限。太长会挤占后续每一轮的历史预算，
#: 而它只是给她自己看的备忘，不是给用户的描述。
OBSERVATION_MAX_CHARS = 40
_ANIMATION_FRAMES = (
    "其中一条是动图：下面那几帧是我按时间均匀抽出来的，可能没覆盖全部动作，"
    "不要断言你没看到的那部分。"
)
_ANIMATION_SINGLE_FRAME = "其中一条是动图，你只拿到了其中一帧，判断它在做什么时要留有余地。"
_STICKER_NOTE = (
    "其中有图是对方发的表情包（梗图）：认得出这个梗就顺着玩，"
    "认不出就用一句话说不太认得，不要把它当成普通照片去描述画面细节。"
)


def _apply_frame_budget(
    candidates: Sequence[tuple[str, str, str]], max_images: int
) -> tuple[list[tuple[str, str, str]], str]:
    """按消息数量分配图片预算，返回 ``(保留的候选, 动图披露文字)``。

    跨语言契约里 `ImagePart` 没有帧字段，所以"同一条消息带多张图"就是一张动图的
    多帧——通道侧把动图解码成均匀采样的几帧，各上传一张。模型一次最多吃
    `vision_max_images` 张，所以同一批里消息越多，每条能分到的帧越少；
    宁可只给一帧，也不能退化成"图片太多了"整轮不看。
    """
    per_message = Counter(message_id for message_id, _, _ in candidates)
    if not per_message:
        return [], ""
    # 每条消息先保 1 帧（保证"每张图都被看到"），剩下的预算优先给帧多的动图。
    allowance = dict.fromkeys(per_message, 1)
    remaining = max_images - len(per_message)
    for message_id, count in per_message.most_common():
        if remaining <= 0:
            break
        extra = min(count - 1, remaining)
        allowance[message_id] += extra
        remaining -= extra
    kept: list[tuple[str, str, str]] = []
    used: Counter[str] = Counter()
    saw_truncated = False
    for candidate in candidates:
        message_id = candidate[0]
        if used[message_id] >= allowance[message_id]:
            saw_truncated = saw_truncated or per_message[message_id] > 1
            continue
        used[message_id] += 1
        kept.append(candidate)
    saw_multiple = any(count > 1 for count in used.values())
    note = (_ANIMATION_FRAMES if saw_multiple else "") + (
        _ANIMATION_SINGLE_FRAME if saw_truncated else ""
    )
    return kept, note


def image_refs(content: Mapping[str, Any]) -> tuple[str, ...]:
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ()
    return tuple(
        str(part.get("media_ref") or "")
        for part in parts
        if isinstance(part, dict) and part.get("type") == "image"
    )


def has_sticker_image(content: Mapping[str, Any]) -> bool:
    """这条消息里是否有微信原生表情包（通道在 ImagePart 上打了 ``is_sticker``）。

    **必须告诉模型**：实测她收到一张 33 帧的梗图动图，回的是"这背影一看就是
    死磕屏幕呢"——她把梗图当成了一张普通照片在描述画面细节，完全没意识到
    "这是一张有梗的表情包"。这不是模型不会认梗，是我们没给它这个前提。
    """
    parts = content.get("parts")
    if not isinstance(parts, list):
        return False
    return any(
        isinstance(part, dict) and part.get("type") == "image" and part.get("is_sticker")
        for part in parts
    )


def sticker_md5s(content: Mapping[str, Any]) -> tuple[str, ...]:
    """这条消息里那些原生表情的**微信 md5**（通道在 ``ImagePart`` 上带的）。

    ``is_sticker`` 只说"这是表情包"，md5 才能把它和她收藏夹里那张对上。
    没有 md5 的表情只能看、不能回发，也不能收藏。
    """
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ()
    found: list[str] = []
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "image":
            continue
        md5 = str(part.get("sticker_md5") or "").strip().lower()
        if len(md5) == 32 and md5 not in found:
            found.append(md5)
    return tuple(found)


def image_captions(content: Mapping[str, Any]) -> tuple[str, ...]:
    """通道给图片打的说明（例如"这是视频封面，只看到这一幕"）。

    用契约里已有的 ``ImagePart.caption`` 而不是新增字段：这句话属于那张图，
    丢了它就等于让模型把视频封面当成完整视频。
    """
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ()
    return tuple(
        str(part.get("caption") or "").strip()
        for part in parts
        if isinstance(part, dict)
        and part.get("type") == "image"
        and str(part.get("caption") or "").strip()
    )


def image_failure(content: Mapping[str, Any]) -> str:
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    return next(
        (
            str(part.get("text") or _UNAVAILABLE)[:180]
            for part in parts
            if isinstance(part, dict)
            and part.get("type") == "system"
            and part.get("event") == "media.image_unavailable"
        ),
        "",
    )


async def load_images(
    current: Sequence[PendingMessage],
    history: Sequence[HistoryMessage],
    *,
    store: ImageStore | None,
    at: datetime,
    max_images: int,
    agent_id: str,
    follow_up_text: str = "",
) -> tuple[tuple[LlmImage, ...], str, str]:
    """返回 ``(images, image_error, media_note)``。

    ``image_error`` 非空表示**整轮没有可用图片**，调用方应直接回错误话术。
    ``media_note`` 非空表示**部分图片没读到，或者看到的是动图抽帧**：仍然用已读到的图
    生成回复，但必须告知模型"有东西没看到"，否则它会答非所问或假装看过。

    实测事故：用户连发一个动图表情 + 一张静态图，两条落在同一批次。
    旧实现只要批里有任何一条媒体失败就 `return (), failure`，把同一批**已经
    上传成功的静态图**一起丢掉，于是整轮成本为 0、只回模板错误——用户看到
    "我问了图片它没回"。
    """
    tail = current[-1]
    candidates = [
        (item.message_id, item.sender_channel_user_id, ref)
        for item in current
        for ref in image_refs(item.content)
        if item.sender_channel_user_id != agent_id
    ]
    failure = next(
        (image_failure(item.content) for item in current if image_failure(item.content)), ""
    )
    # 全失败才算致命；部分失败降级为提示，不能连累同批能读的图。
    if failure and not candidates:
        return (), failure, ""
    partial_note = (
        "这一轮里有图片没能读取（格式不支持，或者本机没缓存到）。"
        "只针对你确实看到的图片回应，不要假装看到了没读到的那张；必要时让她重发静态截图。"
        if failure
        else ""
    )
    if not candidates and _FOLLOW_UP.search(follow_up_text):
        for item in reversed(history):
            if item.sender_channel_user_id == tail.sender_channel_user_id and timedelta(
                0
            ) <= at - item.occurred_at <= timedelta(minutes=5):
                refs = image_refs(item.content)
                if refs:
                    candidates.extend(
                        (item.message_id, item.sender_channel_user_id, ref) for ref in refs
                    )
                    break
    if not candidates:
        return (), "", ""
    if store is None:
        return (), "图片理解还没启用，可以先用文字告诉我图片的内容。", ""
    # 上限按"消息"算，不按"图"算：多帧属于同一张图，超限的判定不该被帧数放大。
    if len({message_id for message_id, _, _ in candidates}) > max_images:
        return (), f"这轮图片太多了，一次最多看 {max_images} 张图，我再一起看。", ""
    candidates, animation_note = _apply_frame_budget(candidates, max_images)
    # 通道给的说明（视频封面）必须传下去：封面只有一帧，模型不知道就会当成
    # "这就是视频的全部内容"。
    caption_note = "".join(
        f"注意：{text}"
        for text in dict.fromkeys(
            caption for item in current for caption in image_captions(item.content)
        )
    )
    sticker_note = (
        _STICKER_NOTE
        if any(
            has_sticker_image(item.content)
            for item in current
            if item.sender_channel_user_id != agent_id
        )
        else ""
    )
    note = partial_note + animation_note + caption_note + sticker_note
    images: list[LlmImage] = []
    try:
        for message_id, sender, ref in candidates:
            images.append(
                await store.read(
                    ref,
                    ImageScope(
                        tenant_id=tail.tenant_id,
                        channel_instance_id=tail.channel_instance_id,
                        conversation_id=tail.conversation_id,
                        sender_channel_user_id=sender,
                        message_id=message_id,
                    ),
                    at=at,
                )
            )
    except MediaError as exc:
        structlog.get_logger(__name__).warning(
            "media.load_failed", message_id=tail.message_id, code=exc.code
        )
        return (
            (),
            (
                "图片处理暂时不可用，请稍后重试。"
                if exc.code == "image_storage_unavailable"
                else _UNAVAILABLE
            ),
            "",
        )
    return tuple(images), "", note
