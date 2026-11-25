from __future__ import annotations

import logging
import re
import sqlite3
import struct
from collections.abc import Callable
from typing import Any

import httpx

from nexus_channel_wechat.appmsg import APPMSG_TYPES
from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.mapper import to_canonical_event
from nexus_channel_wechat.media_codec import MAX_FRAMES, ImageDecodeError
from nexus_channel_wechat.media_keys import MediaKeyError
from nexus_channel_wechat.messages import RawMessage

LOGGER = logging.getLogger("nexus.channel.wechat.media")
_IMAGES = frozenset({"image", "图片", "3"})
_STICKERS = frozenset({"emoji", "动画表情", "表情", "47"})
_VIDEOS = frozenset({"video", "视频", "43"})
_VOICES = frozenset({"voice", "语音", "34"})
#: 引用消息（appmsg 里带 refermsg）在本地库里的 type——判据只有一处，见 appmsg.APPMSG_TYPES。
_QUOTED_MEDIA_TYPES = APPMSG_TYPES
#: 引用内容里"本机能读到素材"的类型：表情按 md5、图片按 svrid。
_QUOTED_MEDIA_KINDS = frozenset({"表情", "图片"})
_UPLOAD_ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error, struct.error, httpx.HTTPError)

#: 原生表情消息的正文是 ``<msg><emoji md5="…"/></msg>``，md5 就在里面。
#: 用正则而不是 XML 解析：正文偶尔带残留转义，正则对它是幂等的。
_EMOJI_MD5 = re.compile(r"""<emoji\b[^>]*\bmd5\s*=\s*["']([0-9a-fA-F]{32})["']""")
#: 没有 md5 属性时退一步认 ``cdnurl``/属性顺序不同的写法：抓任何 32 位十六进制。
_SOLE_MD5 = re.compile(r"\b([0-9a-f]{32})\b")
_MD5 = re.compile(r"[0-9a-f]{32}")


def _sticker_md5(content: str) -> str:
    """从表情消息的正文里取微信自己的 md5（取不到返回空串）。

    **为什么非要它**：入站表情上传成 ``image:<hash>`` 之后，"她看到过这张图"
    与"她能不能回发/收藏这张"就分家了——后者必须知道微信侧的 md5。
    只带 hash 的后果是：她见过一张好笑的图，却永远无法在以图还图时用上它。
    """
    if not content:
        return ""
    match = _EMOJI_MD5.search(content)
    if match is not None:
        return match.group(1).lower()
    if "<emoji" not in content.lower():
        return ""
    sole = _SOLE_MD5.findall(content.lower())
    return sole[0] if len(sole) == 1 else ""


#: 视频只看到封面一帧，必须说清楚，否则模型会把封面当成整段视频的内容。
_VIDEO_CAPTION = "这是一段视频的封面（只看得到这一幕，不是全部画面）"


class DeferredMediaError(RuntimeError):
    def __init__(self, code: str, fallback_event: dict[str, Any]) -> None:
        super().__init__(code)
        self.code = code
        self.fallback_event = fallback_event


class ImageEventMapper:
    def __init__(
        self,
        *,
        config: ChannelConfig,
        read: Callable[[RawMessage], tuple[bytes, ...]] | None,
        read_sticker: Callable[[RawMessage], tuple[bytes, ...]] | None = None,
        read_video: Callable[[RawMessage], tuple[bytes, ...]] | None = None,
        read_voice: Callable[[RawMessage], str] | None = None,
        read_quoted: Callable[[RawMessage], tuple[bytes, ...]] | None = None,
        read_quoted_voice: Callable[[RawMessage], str] | None = None,
        upload: Callable[[dict[str, Any], bytes], dict[str, Any]] | None,
        defer_missing_local: bool = False,
        whitelist: Callable[[], tuple[str, ...]] | None = None,
    ) -> None:
        self._config = config
        self._read = read
        self._read_sticker = read_sticker
        self._read_video = read_video
        self._read_voice = read_voice
        self._read_quoted = read_quoted
        self._read_quoted_voice = read_quoted_voice
        self._upload = upload
        self._defer_missing_local = defer_missing_local
        #: 每次判定都**现取**名单：启动时读一次的那份，
        #: 会让"刚加进白名单的群"一直被判未获准（2026-11-24 实测 11 次）。
        self._whitelist = whitelist

    def _allowed(self, chat_id: str) -> bool:
        if self._whitelist is None:
            return chat_id in self._config.whitelist
        return chat_id in self._whitelist()

    def _quoted_event(self, event: dict[str, Any], raw: RawMessage) -> None:
        """对方引用了表情/图片/语音时，把**被引用的那条内容**也读出来。

        以前只写 ``[非文本]``：她知道"对方引用了点什么"，但既看不到内容，
        也接不上"这个图你有何看法"这种问句——实测她就回了一句
        "图没带过来，我这边只看到文字"。

        **就地追加，不接管事件**：语音消息本身可能既是一条语音、又是对某条消息的
        回复，两者都要保留（早先"接管"写法会吃掉后半段）。
        """
        if not raw.quoted_md5 and not raw.quoted_server_id:
            return
        if not self._allowed(raw.chat_id):
            return
        if raw.quoted_kind == "语音" or (not raw.quoted_kind and raw.msg_type in _VOICES):
            self._quoted_voice_event(event, raw)
            return
        # 链接/文件/视频类引用没有本地素材可读，直接不碰（否则会白扫一遍本地库）。
        if raw.quoted_kind and raw.quoted_kind not in _QUOTED_MEDIA_KINDS:
            return
        self._quoted_image_event(event, raw)

    def _quoted_voice_event(self, event: dict[str, Any], raw: RawMessage) -> None:
        """被引用的是语音：补一句转写。

        语音消息"回复某条消息"时引用信息里只有 ``svrid``（没有 content），
        所以要按 svrid 反查原语音；查不到时**说清"这是在回复某条消息"**——
        不写这句，模型会把一条回复当成一句凭空冒出来的话。
        """
        text = ""
        if self._read_quoted_voice is not None:
            try:
                text = self._read_quoted_voice(raw)
            except Exception as exc:
                LOGGER.info(
                    "media.quoted_voice_unavailable message_id=%s error_type=%s",
                    event["message"]["message_id"],
                    type(exc).__name__,
                )
        if text:
            event["content_parts"] = [
                *event["content_parts"],
                {"type": "text", "text": f"[对方引用的那条语音说的是] {text}"},
            ]
            return
        if raw.msg_type in _VOICES and raw.quoted_server_id:
            event["content_parts"] = [
                *event["content_parts"],
                {"type": "text", "text": "（这条语音是在回复某条消息，被回复的那条我这边看不到）"},
            ]

    def _quoted_image_event(self, event: dict[str, Any], raw: RawMessage) -> None:
        """被引用的是表情/图片：把那张图交给模型看。

        表情按 md5 定位；图片只能按 svrid 反查本地行（文件名不是正文里的 md5）。
        读不到就保持 ``[引用了一个表情]`` 这类占位——引用的问题本身还能用文字回答。
        """
        if self._read_quoted is None or self._upload is None:
            return
        # 与普通图片同一条隐私边界：视觉关掉时不该把被引用的图也发出去。
        if not self._config.vision_enabled:
            return
        try:
            frames = tuple(self._read_quoted(raw))[:MAX_FRAMES]
        except Exception as exc:
            LOGGER.info(
                "media.quoted_unavailable message_id=%s kind=%s error_type=%s",
                event["message"]["message_id"],
                raw.quoted_kind,
                type(exc).__name__,
            )
            return
        kind = raw.quoted_kind or "图片"
        parts: list[dict[str, Any]] = []
        for frame in frames:
            try:
                part = self._upload(event, frame)
            except _UPLOAD_ERRORS as exc:
                LOGGER.warning(
                    "media.quoted_upload_failed message_id=%s error_type=%s",
                    event["message"]["message_id"],
                    type(exc).__name__,
                )
                continue
            parts.append(
                {
                    **part,
                    "caption": f"这是对方刚刚引用的一条{kind}，不是新发的消息；对方问的是它。",
                    "is_sticker": kind == "表情",
                    **(
                        {"sticker_md5": raw.quoted_md5}
                        if kind == "表情" and _MD5.fullmatch(raw.quoted_md5 or "")
                        else {}
                    ),
                }
            )
        if parts:
            event["content_parts"] = [*event["content_parts"], *parts]

    def _voice_event(self, event: dict[str, Any], raw: RawMessage) -> dict[str, Any]:
        """语音：转写成功就用文本替换 ``[语音]`` 占位，失败保持原样。

        语音**不走视觉开关**（它不是看一眼的事），但同样只在白名单会话里做——
        转写会把音频发到第三方 ASR，这是隐私边界，不能因为"顺手"就放开。
        """
        if self._read_voice is None or not self._allowed(raw.chat_id):
            return event
        if raw.sender_id == self._config.self_wxid:
            return event
        try:
            text = self._read_voice(raw)
        except Exception as exc:  # 转写是增强项，任何异常都退回占位
            LOGGER.warning(
                "voice.transcribe_failed message_id=%s error_type=%s",
                event["message"]["message_id"],
                type(exc).__name__,
            )
            return event
        if text:
            # 标记从"你听到的"写起：写成"已转成文字"时，模型会理解成
            # "别人替我转了文字、但我没听到"，于是回「我真听不到、你打字吧」——
            # 连续两次真机实测都这样（见方案 §46）。文字就是她听到的内容。
            event["content_parts"] = [{"type": "text", "text": f"[你听到的语音] {text}"}]
        return event

    @staticmethod
    def _unavailable(
        event: dict[str, Any],
        *,
        message_id: str,
        code: str,
        text: str,
        error_type: str = "not_attempted",
        log_warning: bool = True,
    ) -> dict[str, Any]:
        if log_warning:
            LOGGER.warning(
                "image.unavailable message_id=%s code=%s error_type=%s",
                message_id,
                code,
                error_type,
            )
        event["content_parts"] = [
            {"type": "system", "event": "media.image_unavailable", "text": text},
            {"type": "text", "text": "[图片读取失败]"},
        ]
        return event

    def __call__(self, raw: RawMessage) -> dict[str, Any]:
        event = to_canonical_event(raw, config=self._config)
        # 语音先转写：一条语音**同时**可能是在回复某条消息，两者都要保留。
        if raw.msg_type in _VOICES:
            event = self._voice_event(event, raw)
        if raw.quoted_md5 or raw.quoted_server_id:
            self._quoted_event(event, raw)
            return event
        if raw.msg_type not in _IMAGES | _STICKERS | _VIDEOS:
            return event
        if raw.sender_id == self._config.self_wxid:
            return event
        message_id = event["message"]["message_id"]
        is_sticker = raw.msg_type in _STICKERS
        is_video = raw.msg_type in _VIDEOS
        if not self._config.vision_enabled:
            return self._unavailable(
                event,
                message_id=message_id,
                code="vision_disabled",
                text=(
                    "表情识别目前未启用；这条消息只包含微信原生表情标记。"
                    if is_sticker
                    else "视频识别目前未启用；这条消息只有视频标记，没有画面。"
                    if is_video
                    else "图片识别目前未启用；这条消息只包含图片标记，没有图片内容。"
                ),
            )
        if not self._allowed(raw.chat_id):
            return self._unavailable(
                event,
                message_id=message_id,
                code="vision_chat_not_allowlisted",
                text="此会话未获准进行图片识别；图片不会发送给模型。",
            )
        if is_sticker and self._read_sticker is None:
            return self._unavailable(
                event,
                message_id=message_id,
                code="sticker_reader_not_ready",
                text="收到的是微信原生表情标记，但本地表情读取器尚未就绪。",
            )
        if is_video and self._read_video is None:
            return self._unavailable(
                event,
                message_id=message_id,
                code="video_reader_not_ready",
                text="收到的是视频，但本地视频封面读取器尚未就绪。",
            )
        try:
            read = (
                self._read_sticker if is_sticker else self._read_video if is_video else self._read
            )
            if read is None or self._upload is None:
                raise ValueError("image_reader_not_ready")
            frames = tuple(read(raw))[:MAX_FRAMES]
            if not frames or any(not frame or len(frame) > 8 * 1024 * 1024 for frame in frames):
                raise ValueError("image_size_invalid")
            parts: list[dict[str, Any]] = []
            failure: Exception | None = None
            for frame in frames:
                try:
                    part = self._upload(event, frame)
                except _UPLOAD_ERRORS as exc:
                    # 一帧传失败不该连累同一条动图里已经传上去的帧。
                    failure = failure or exc
                    continue
                if is_sticker:
                    part = {**part, "is_sticker": True}
                    md5 = _sticker_md5(raw.raw_content)
                    if md5:
                        # 只带 hash 不够：她"看到过"这张图与"能不能回发/收藏"是两件事，
                        # 后者必须知道微信自己的 md5。<emoji> 的 XML 就在正文里，
                        # 不需要为了这一个字段去查本地库。
                        part["sticker_md5"] = md5
                elif is_video:
                    part = {**part, "caption": _VIDEO_CAPTION}
                parts.append(part)
            if not parts:
                raise failure if failure is not None else ValueError("image_upload_failed")
            if len(parts) > 1:
                LOGGER.info("image.frames_attached message_id=%s frames=%d", message_id, len(parts))
        except (
            OSError,
            ValueError,
            RuntimeError,
            sqlite3.Error,
            struct.error,
            httpx.HTTPError,
        ) as exc:
            if (
                self._defer_missing_local
                and isinstance(exc, ImageDecodeError)
                and str(exc) == "image_not_available_locally"
            ):
                fallback = self._unavailable(
                    event,
                    message_id=message_id,
                    code=str(exc),
                    text="这张图我没看到，再发一次？",
                    error_type=type(exc).__name__,
                    log_warning=False,
                )
                raise DeferredMediaError(str(exc), fallback) from exc
            if isinstance(exc, (MediaKeyError, ImageDecodeError)):
                code = str(exc)
            elif isinstance(exc, httpx.HTTPStatusError):
                code = f"image_upload_http_{exc.response.status_code}"
            elif isinstance(exc, httpx.HTTPError):
                code = "image_upload_failed"
            else:
                code = "image_processing_failed"
            unavailable = (
                "图我暂时看不了，等下再发一次？"
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500
                else "图我现在看不了，先用文字跟我说吧。"
                if isinstance(exc, MediaKeyError)
                else (
                    "这张动图我解不开，你截个图发我？"
                    if isinstance(exc, ImageDecodeError)
                    and str(exc) == "image_animation_unsupported"
                    else (
                        "图传不上来，先用文字说吧。"
                        if isinstance(exc, httpx.HTTPStatusError)
                        else "视频封面我没看到，先用文字说一句？"
                        if is_video
                        else "这张图我没看到，再发一次？"
                    )
                )
            )
            return self._unavailable(
                event,
                message_id=message_id,
                code=code,
                text=unavailable,
                error_type=type(exc).__name__,
            )
        else:
            event["content_parts"] = parts
        return event
