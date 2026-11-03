"""接收 CanonicalEvent 的用例。

这是 P1 的垂直切片：一次穿透 interface → application → domain → infrastructure。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from nexus.modules.conversation.application.ports import (
    ConversationUnitOfWork,
    InboundEventRecord,
    OutboxMessage,
)
from nexus.modules.conversation.domain.conversation import Conversation, ReceiveOutcome
from nexus.modules.conversation.domain.value_objects import (
    ConversationKind,
    ConversationScope,
    IncomingMessage,
)
from nexus.shared.application.clock import Clock
from nexus.shared.application.result import Err, Ok, Result
from nexus.shared.domain.errors import DomainError


@dataclass(frozen=True, kw_only=True)
class ReceiveEventCommand:
    record: InboundEventRecord
    scope: ConversationScope
    conversation_kind: ConversationKind
    conversation_title: str | None = None
    message: IncomingMessage | None = None
    content: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class ReceiveEventResult:
    conversation_id: str
    duplicate: bool
    outcome: ReceiveOutcome | None = None


class ReceiveEventHandler:
    """入站事件接收用例。

    事务边界：整个 ``handle`` 是一个事务。
    重复事件在写入前即返回，不产生任何副作用。
    """

    def __init__(
        self,
        uow_factory: Callable[[], ConversationUnitOfWork],
        clock: Clock,
        *,
        social_enabled: bool = False,
        agent_channel_user_id: str = "",
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._social_enabled = social_enabled
        self._agent_channel_user_id = agent_channel_user_id

    async def handle(self, command: ReceiveEventCommand) -> Result[ReceiveEventResult, DomainError]:
        conversation_id = command.record.conversation_id
        outcome: ReceiveOutcome | None = None

        try:
            async with self._uow_factory() as uow:
                inserted = await uow.inbound_events.add_if_absent(command.record)
                if not inserted:
                    return Ok(ReceiveEventResult(conversation_id=conversation_id, duplicate=True))

                conversation = await uow.conversations.get(conversation_id)
                if conversation is None:
                    conversation = Conversation(
                        conversation_id,
                        scope=command.scope,
                        kind=command.conversation_kind,
                        title=command.conversation_title,
                    )
                else:
                    conversation.assert_scope(command.scope)

                if command.message is not None:
                    outcome = conversation.receive(command.message, now=self._clock.now())

                # 会话必须先落库：messages 有外键指向 conversations，
                # 新会话若先插消息会触发 ForeignKeyViolation。
                await uow.conversations.save(conversation)

                if command.message is not None:
                    await uow.messages.add(conversation_id, command.message, command.content)
                    if (
                        self._social_enabled
                        and self._agent_channel_user_id
                        and command.message.sender_channel_user_id == self._agent_channel_user_id
                    ):
                        await uow.social.confirm(
                            tenant_id=command.record.tenant_id,
                            channel_type=command.record.channel_type,
                            channel_instance_id=command.record.channel_instance_id,
                            agent_id=self._agent_channel_user_id,
                            conversation_id=conversation_id,
                            message_id=command.message.message_id,
                            occurred_at=command.message.occurred_at,
                            content=command.content,
                        )

                for event in conversation.pull_events():
                    await uow.outbox.add(
                        OutboxMessage(
                            aggregate_type="conversation",
                            aggregate_id=conversation.id,
                            event_type=event.event_name,
                            payload=event.to_payload(),
                        )
                    )

                await uow.commit()
        except DomainError as error:
            return Err(error)

        return Ok(
            ReceiveEventResult(
                conversation_id=conversation_id,
                duplicate=False,
                outcome=outcome,
            )
        )
