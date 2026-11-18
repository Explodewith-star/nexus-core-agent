"""Conversation 聚合。

聚合负责的不变量：

* **I2 序号单调**：同一会话内 ``channel_sequence`` 只增不减；乱序（含重复）消息
  仍然被接受并计数，但**不推进** ``last_sequence``。
* **I3 作用域一致**：事件的作用域必须与会话自身一致。
* **I5 活跃时间单调**：``last_activity_at`` 不因乱序事件而倒退。

注意：I1（重复投递）**不属于聚合**——它由存储层唯一约束 + 用例层的
``add_if_absent`` 保证，两者不可混为一谈。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from nexus.modules.conversation.domain.value_objects import (
    ConversationKind,
    ConversationScope,
    IncomingMessage,
)
from nexus.shared.domain.base import AggregateRoot
from nexus.shared.domain.errors import InvalidValueError, ScopeMismatchError
from nexus.shared.domain.events import DomainEvent


class ReceiveOutcome(StrEnum):
    """接收结果。``OUT_OF_ORDER`` 表示已接收但未推进序列号。"""

    ACCEPTED = "accepted"
    OUT_OF_ORDER = "out_of_order"


@dataclass(frozen=True, kw_only=True)
class MessageReceived(DomainEvent):
    conversation_id: str
    message_id: str
    channel_sequence: int | None
    sender_channel_user_id: str


class Conversation(AggregateRoot[str]):
    """会话聚合根。标识为 ``conversation_id``。"""

    def __init__(
        self,
        conversation_id: str,
        *,
        scope: ConversationScope,
        kind: ConversationKind,
        title: str | None = None,
        display_name: str | None = None,
        message_count: int = 0,
        last_sequence: int | None = None,
        last_activity_at: datetime | None = None,
        version: int = 0,
    ) -> None:
        if not conversation_id:
            raise InvalidValueError("conversation_id 不能为空")
        if message_count < 0:
            raise InvalidValueError("message_count 不能为负", message_count=message_count)

        super().__init__(conversation_id, version=version)
        self._scope = scope
        self._kind = kind
        self._title = title
        self._display_name = display_name
        self._message_count = message_count
        self._last_sequence = last_sequence
        self._last_activity_at = last_activity_at

    # ------------------------------------------------------------------ 读取
    @property
    def scope(self) -> ConversationScope:
        return self._scope

    @property
    def kind(self) -> ConversationKind:
        return self._kind

    @property
    def title(self) -> str | None:
        return self._title

    @property
    def display_name(self) -> str | None:
        """人看得懂的名字。空 = 还不知道。"""
        return self._display_name

    def rename(self, candidate: str | None) -> bool:
        """渠道报来一个名字，值得记就记下，返回是否变化。

        **判据只有一条：它得像名字。** 首次创建会话时渠道常常只能给出
        ``xxx@chatroom``，写进去等于没名字（"在哪里认识的"就渲染成 id）；
        所以要等到真有群名/备注再来。这是纯函数：不读时钟、不查库。
        """
        name = (candidate or "").strip()
        if not name or name == self.id or name == self._display_name:
            return False
        self._display_name = name
        return True

    @property
    def message_count(self) -> int:
        return self._message_count

    @property
    def last_sequence(self) -> int | None:
        return self._last_sequence

    @property
    def last_activity_at(self) -> datetime | None:
        return self._last_activity_at

    # ------------------------------------------------------------------ 行为
    def assert_scope(self, scope: ConversationScope) -> None:
        """I3：作用域必须完全一致，否则拒绝。"""
        if self._scope != scope:
            raise ScopeMismatchError(
                "事件作用域与会话不一致",
                expected=str(self._scope),
                actual=str(scope),
            )

    def receive(self, message: IncomingMessage, *, now: datetime) -> ReceiveOutcome:
        """接收一条消息，返回接收结果并记录领域事件。"""
        outcome = ReceiveOutcome.ACCEPTED
        sequence = message.channel_sequence

        if sequence is not None:
            if sequence < 0:
                raise InvalidValueError("channel_sequence 不能为负", channel_sequence=sequence)
            if self._last_sequence is not None and sequence <= self._last_sequence:
                outcome = ReceiveOutcome.OUT_OF_ORDER
            else:
                self._last_sequence = sequence

        self._message_count += 1
        if self._last_activity_at is None or message.occurred_at > self._last_activity_at:
            self._last_activity_at = message.occurred_at

        self.record_event(
            MessageReceived(
                occurred_at=now,
                conversation_id=self.id,
                message_id=message.message_id,
                channel_sequence=sequence,
                sender_channel_user_id=message.sender_channel_user_id,
            )
        )
        return outcome
