"""出站发送。

沿用 demo 的**三态语义**（``ok`` / ``skipped`` / ``failed``）：
绝不把"疑似成功"当成功——这是长跑系统最容易骗自己的地方。

当前阶段只实现 ``DrySender``；真实 UIA 发送属于 P3-2，需要微信已登录且窗口可用。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

LOGGER = logging.getLogger("nexus.channel.wechat.sender")


@dataclass(frozen=True, kw_only=True)
class SendResult:
    ok: bool
    detail: str = ""
    dry_run: bool = False
    skipped: bool = False


class OutboundSender(Protocol):
    def send_text(self, conversation_id: str, text: str) -> SendResult: ...


class DrySender:
    """只记录，不触碰微信。"""

    def send_text(self, conversation_id: str, text: str) -> SendResult:
        LOGGER.info("[dry] -> %s: %s", conversation_id, text.replace("\n", " ⏎ "))
        return SendResult(ok=True, detail="dry-run", dry_run=True)


class UiaSenderNotImplementedError(RuntimeError):
    pass


class UiaSender:
    """真实发送占位。

    实现时必须满足 DR-006 的六条约束：独立进程、版本自检、锚点外置、
    发前会话硬校验、落库回读确认、崩溃不影响核心。
    """

    def send_text(self, conversation_id: str, text: str) -> SendResult:
        raise UiaSenderNotImplementedError(
            "UIA 发送尚未实现（P3-2）。当前请使用 NEXUS_CHANNEL_SEND_BACKEND=dry"
        )


def build_sender(backend: str) -> OutboundSender:
    if backend == "dry":
        return DrySender()
    if backend == "uia":
        return UiaSender()
    raise ValueError(f"未知的 send_backend: {backend}")
