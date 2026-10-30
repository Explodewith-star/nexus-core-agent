"""conversation 领域的值对象。

值对象不可变、按值相等，构造即校验——非法状态无法被创建出来。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError


class ConversationKind(StrEnum):
    DIRECT = "direct"
    GROUP = "group"
    CHANNEL = "channel"
    BROADCAST = "broadcast"


@dataclass(frozen=True, kw_only=True)
class ConversationScope(ValueObject):
    """会话作用域。事件与聚合的作用域必须完全一致。"""

    tenant_id: str
    channel_type: str
    channel_instance_id: str
    workspace_id: str | None = None

    def __post_init__(self) -> None:
        for name in ("tenant_id", "channel_type", "channel_instance_id"):
            if not getattr(self, name):
                raise InvalidValueError(f"{name} 不能为空")


@dataclass(frozen=True, kw_only=True)
class IncomingMessage(ValueObject):
    """从渠道事件中提取出的、领域可理解的消息。"""

    message_id: str
    sender_channel_user_id: str
    occurred_at: datetime
    channel_sequence: int | None = None

    def __post_init__(self) -> None:
        if not self.message_id:
            raise InvalidValueError("message_id 不能为空")
        if not self.sender_channel_user_id:
            raise InvalidValueError("sender_channel_user_id 不能为空")
