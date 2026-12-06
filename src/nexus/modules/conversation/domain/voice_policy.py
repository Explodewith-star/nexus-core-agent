"""她这一轮该不该「用语音说」（纯函数）。

为什么这件事必须在平台侧先判、而不是让通道自己决定：**"说"和"怎么说"是两件事**。
通道只知道自己能不能录音；而"现在这个时间、这个场合、这句话适不适合用声音"
是对话策略的一部分，属于可回放、可灰度的领域逻辑。

五条判据，每条都对应一次真机上会尴尬的情形：

* **会话类型**：普通私聊和群聊可参与，微信通道按实时白名单核验目标。
* **字数窗口**：太短（"嗯"）没必要；太长（>60 字）像在念稿，TTS 还按字计费。
* **静默时段**：凌晨发语音会把对方吵醒，文字不会。
* **说得出来**：代码、命令行、网址、大段英文读出来对方听不懂，还会被念错。
* **采样**：语音是"有时候"才有的语气；每句都发语音会变成播报。
  采样用**消息 id 的稳定哈希**，所以同一条消息永远得到同一个判定（可重放、可对比）。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from nexus.modules.conversation.domain.quiet_hours import QuietHours
from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError

#: 值得读出来的最大长度。超过就该发文字：语音条读到一半对方会跳出去看别的。
DEFAULT_MAX_CHARS = 60
#: 低于这个长度没必要用语音（一个"嗯"占用一条语音条，比文字更打扰）。
DEFAULT_MIN_CHARS = 2
#: 默认采样率：三条回复里大约一条是语音。真人也不会每条都按着说话。
DEFAULT_PROBABILITY_PERCENT = 35

_CODEISH = re.compile(
    r"(`|https?://|www\.|\b[a-z_][a-z0-9_]*\s*\([^)]*\)|\d{5,}|\d+\.\d+\.\d+|[\r\n])",
    re.IGNORECASE,
)
_MODALITY = {
    "用语音回": "voice",
    "用语音回一句": "voice",
    "用语音回我": "voice",
    "用语音回我一句": "voice",
    "用语音回复": "voice",
    "发条语音": "voice",
    "发文字": "text",
    "用文字回": "text",
    "用文字回我": "text",
    "用文字回复": "text",
    "不要发语音": "text",
    "别用语音回我": "text",
    "别发语音": "text",
    "不要用语音回我": "text",
}
_EDGE_PUNCTUATION = " ，,。.!！?？"
_LEADING_WECHAT_MENTION = re.compile(r"^@[^@\r\n]+?\u2005|^@[^@\s]+[ \t]+")


def requested_modality(
    text: str | None, *, wechat_mention: bool = False, direct_address: str = ""
) -> str:
    """Recognize a standalone request or a request followed by the user's message."""
    body = (text or "").strip()
    if wechat_mention:
        body = _LEADING_WECHAT_MENTION.sub("", body, count=1).lstrip()
    elif name := direct_address.strip():
        body = re.sub(rf"^@?{re.escape(name)}(?:[^\S\r\n]|[，,：:])+", "", body, count=1)
    clause = re.split(r"[，,。！!？?：:\n]", body, maxsplit=1)[0].strip()
    if clause.startswith("请"):
        clause = clause[1:].lstrip()
    mode = _MODALITY.get(clause.rstrip(_EDGE_PUNCTUATION), "")
    if mode == "voice" and any(p in body for p in ("不要发语音", "用文字回", "发文字")):
        return "text"
    return mode


class VoiceReason(StrEnum):
    """闭集机器码。``ok`` 之外全部写日志，值不值得发语音永远查得清。"""

    OK = "voice_ok"
    DISABLED = "voice_disabled"
    NOT_DIRECT = "voice_not_direct"
    TOO_SHORT = "voice_too_short"
    TOO_LONG = "voice_too_long"
    QUIET_HOURS = "voice_quiet_hours"
    UNSPEAKABLE = "voice_unspeakable"
    SAMPLED_OUT = "voice_sampled_out"
    TEXT_REQUESTED = "voice_text_requested"


@dataclass(frozen=True, kw_only=True)
class VoiceConfig(ValueObject):
    enabled: bool = False
    min_chars: int = DEFAULT_MIN_CHARS
    max_chars: int = DEFAULT_MAX_CHARS
    probability_percent: int = DEFAULT_PROBABILITY_PERCENT
    quiet_hours: QuietHours | None = None
    test_chat_id: str = ""
    test_until: datetime | None = None
    unrestricted_owner_chat_id: str = ""

    def __post_init__(self) -> None:
        if self.min_chars < 0:
            raise InvalidValueError("min_chars 不能为负", value=self.min_chars)
        if self.max_chars <= self.min_chars:
            raise InvalidValueError("max_chars 必须大于 min_chars", value=self.max_chars)
        if not 0 <= self.probability_percent <= 100:
            raise InvalidValueError(
                "probability_percent 必须在 0~100", value=self.probability_percent
            )


def is_speakable(text: str) -> bool:
    """这句话读出来对方听得懂吗。

    判据刻意粗糙且保守：宁可漏一条语音，也不要让模型念一串命令。
    英文/数字占比过高时同样判不可说——"redis 内存满了先看 used_memory_rss"
    读出来全是字母，对方还得回头翻记录。
    """
    body = (text or "").strip()
    if not body:
        return False
    if _CODEISH.search(body):
        return False
    ascii_count = sum(1 for ch in body if ch.isascii() and not ch.isspace())
    visible = sum(1 for ch in body if not ch.isspace())
    return visible > 0 and ascii_count / visible <= 0.4


def _sampled_in(message_id: str, percent: int) -> bool:
    """稳定哈希采样：同一条消息永远同一个答案，不依赖进程内随机数。

    用 SHA-1 只是要一个稳定散列，不涉及安全用途（S324 是通用告警）。
    """
    if percent >= 100:
        return True
    if percent <= 0:
        return False
    digest = hashlib.sha1(message_id.encode("utf-8")).hexdigest()  # noqa: S324
    return int(digest[:8], 16) % 100 < percent


def decide_voice(
    *,
    text: str | None,
    conversation_kind: str,
    message_id: str,
    now: datetime,
    config: VoiceConfig,
    modality: str = "",
    allow_quiet_test: bool = False,
) -> VoiceReason:
    if not config.enabled:
        return VoiceReason.DISABLED
    if conversation_kind not in {"direct", "group"}:
        return VoiceReason.NOT_DIRECT
    if modality == "text":
        return VoiceReason.TEXT_REQUESTED
    body = (text or "").strip()
    if len(body) < config.min_chars:
        return VoiceReason.TOO_SHORT
    if len(body) > config.max_chars:
        return VoiceReason.TOO_LONG
    if (
        not allow_quiet_test
        and config.quiet_hours is not None
        and config.quiet_hours.contains(now.hour)
    ):
        return VoiceReason.QUIET_HOURS
    if not is_speakable(body):
        return VoiceReason.UNSPEAKABLE
    if modality != "voice" and not _sampled_in(message_id, config.probability_percent):
        return VoiceReason.SAMPLED_OUT
    return VoiceReason.OK
