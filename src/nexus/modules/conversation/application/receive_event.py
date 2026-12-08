"""接收 CanonicalEvent 的用例。

这是 P1 的垂直切片：一次穿透 interface → application → domain → infrastructure。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from uuid import uuid4

from nexus.modules.conversation.application.content import (
    VOICE_REQUEST_PRIORITY,
    VOICE_REQUEST_QUIET_SECONDS,
    is_short_voice_request,
    text_of,
)
from nexus.modules.conversation.application.naming import NamingObservation, SpeakerNaming
from nexus.modules.conversation.application.ports import (
    ConversationUnitOfWork,
    InboundEventRecord,
    OutboxMessage,
)
from nexus.modules.conversation.application.role_relationships import is_role_consent
from nexus.modules.conversation.domain.conversation import Conversation, ReceiveOutcome
from nexus.modules.conversation.domain.knowledge import detect_teaching
from nexus.modules.conversation.domain.memory_control import (
    GroupLearningCommand,
    addressed_to_agent,
    group_learning_command,
    memory_control,
)
from nexus.modules.conversation.domain.participation import group_control
from nexus.modules.conversation.domain.tasks import TaskSpec
from nexus.modules.conversation.domain.value_objects import (
    ConversationKind,
    ConversationScope,
    IncomingMessage,
)
from nexus.modules.conversation.domain.world_state import (
    ConversationState,
    MessageObserved,
)
from nexus.modules.conversation.domain.world_state import (
    reduce as reduce_state,
)
from nexus.shared.application.clock import Clock
from nexus.shared.application.result import Err, Ok, Result
from nexus.shared.application.tracing import Tracer, observe_span
from nexus.shared.domain.errors import DomainError


@dataclass(frozen=True, kw_only=True)
class ReceiveEventCommand:
    record: InboundEventRecord
    scope: ConversationScope
    conversation_kind: ConversationKind
    conversation_title: str | None = None
    message: IncomingMessage | None = None
    content: Mapping[str, Any] = field(default_factory=dict)
    sender_display_name: str | None = None
    """渠道给的发言人显示名（微信群昵称 / 备注）。

    以前这一格根本不存在：事件里有 ``sender.display_name``，映射时被丢掉，
    于是 ``channel_identities.display_name`` 全库没有一个非空值。
    """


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
        agent_display_name: str = "",
        tracer: Tracer | None = None,
        conversation_segments_enabled: bool = False,
        tasks_enabled: bool = False,
        task_quiet_seconds: float = 6,
        voice_fast_reply_enabled: bool = False,
        task_deadline: timedelta = timedelta(minutes=30),
        task_max_attempts: int = 3,
        naming: SpeakerNaming | None = None,
        memory_privacy_controls_enabled: bool = False,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._social_enabled = social_enabled
        self._agent_channel_user_id = agent_channel_user_id
        self._agent_display_name = agent_display_name
        self._conversation_segments_enabled = conversation_segments_enabled
        self._tracer = tracer
        self._tasks_enabled = tasks_enabled
        self._task_quiet_seconds = task_quiet_seconds
        self._voice_fast_reply_enabled = voice_fast_reply_enabled
        self._task_deadline = task_deadline
        self._task_max_attempts = task_max_attempts
        self._naming = naming
        self._memory_privacy_controls_enabled = memory_privacy_controls_enabled

    async def handle(self, command: ReceiveEventCommand) -> Result[ReceiveEventResult, DomainError]:
        with observe_span(
            self._tracer,
            "conversation.receive",
            {
                "tenant_id": command.record.tenant_id,
                "conversation_id": command.record.conversation_id,
                "message_id": command.record.message_id or "",
            },
        ) as span:
            result = await self._handle(command)
            if span is not None:
                if isinstance(result, Err):
                    span.record_error(result.error)
                    span.set_attribute("error_code", result.error.code)
                else:
                    span.set_attribute("duplicate", result.value.duplicate)
            return result

    async def _handle(
        self, command: ReceiveEventCommand
    ) -> Result[ReceiveEventResult, DomainError]:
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
                # 渠道每次都会带会话标题；首次创建时它常常只是 ``xxx@chatroom``。
                # 等到真有群名/备注再写 display_name，否则"在哪里认识的"没法渲染。
                conversation.rename(command.conversation_title)

                if command.message is not None:
                    outcome = conversation.receive(command.message, now=self._clock.now())

                # 会话必须先落库：messages 有外键指向 conversations，
                # 新会话若先插消息会触发 ForeignKeyViolation。
                await uow.conversations.save(conversation)

                if command.message is not None:
                    honor_group_learning = (
                        self._memory_privacy_controls_enabled
                        and command.conversation_kind is ConversationKind.GROUP
                        and command.message.sender_channel_user_id != self._agent_channel_user_id
                    )
                    choice = (
                        group_learning_command(_event_text(command.content))
                        if honor_group_learning
                        else None
                    )
                    await uow.messages.add(
                        conversation_id,
                        command.message,
                        command.content,
                        memory_learning_blocked=choice is not None
                        or self._blocks_memory_learning(command),
                        honor_group_learning=honor_group_learning,
                        group_learning_choice=(
                            choice is GroupLearningCommand.RESUME
                            if choice in (GroupLearningCommand.PAUSE, GroupLearningCommand.RESUME)
                            else None
                        ),
                    )
                    if self._is_pending_question(command):
                        state = await uow.states.load(conversation_id) or ConversationState()
                        await uow.states.save(
                            conversation_id,
                            reduce_state(
                                state,
                                MessageObserved(
                                    message_id=command.message.message_id,
                                    channel_user_id=command.message.sender_channel_user_id,
                                    occurred_at=command.message.occurred_at,
                                    addressed_to_agent=True,
                                ),
                            ),
                        )
                    if (
                        self._tasks_enabled
                        and self._agent_channel_user_id
                        and command.message.sender_channel_user_id != self._agent_channel_user_id
                    ):
                        received_at = self._clock.now()
                        fast_voice = self._voice_fast_reply_enabled and is_short_voice_request(
                            command.content,
                            channel_type=command.record.channel_type,
                            kind=command.conversation_kind,
                            agent_id=self._agent_channel_user_id,
                            agent_display_name=self._agent_display_name,
                        )
                        quiet_seconds = (
                            min(self._task_quiet_seconds, VOICE_REQUEST_QUIET_SECONDS)
                            if fast_voice
                            else self._task_quiet_seconds
                        )
                        await uow.tasks.register(
                            TaskSpec(
                                task_id=str(uuid4()),
                                tenant_id=command.record.tenant_id,
                                conversation_id=conversation_id,
                                source_message_id=command.message.message_id,
                                task_kind="reply",
                                occurred_at=command.message.occurred_at,
                                channel_sequence=command.message.channel_sequence,
                                available_at=received_at + timedelta(seconds=quiet_seconds),
                                deadline_at=received_at + self._task_deadline,
                                max_attempts=self._task_max_attempts,
                                priority=VOICE_REQUEST_PRIORITY if fast_voice else 0,
                            )
                        )
                    if (
                        self._agent_channel_user_id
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

                with observe_span(self._tracer, "conversation.receive_commit"):
                    await uow.commit()
        except DomainError as error:
            return Err(error)

        # 认人放在提交之后：它写的是另外两张表（身份 / 称呼），
        # 不该延长接收事务，也不该因为学不会一个称呼就把整条消息判失败。
        if command.message is not None and self._naming is not None:
            await self._observe_names(command)

        return Ok(
            ReceiveEventResult(
                conversation_id=conversation_id,
                duplicate=False,
                outcome=outcome,
            )
        )

    def _blocks_memory_learning(self, command: ReceiveEventCommand) -> bool:
        body = _event_text(command.content)
        if is_role_consent(body):
            return True
        if not self._memory_privacy_controls_enabled:
            return False
        if command.message is not None and (
            command.message.sender_channel_user_id == self._agent_channel_user_id
        ):
            return True
        if command.conversation_kind is ConversationKind.DIRECT:
            return memory_control(body).stop_write
        mentions = command.content.get("mentions")
        if (
            isinstance(mentions, list)
            and command.message is not None
            and any(
                isinstance(mention, Mapping)
                and mention.get("channel_user_id")
                and mention.get("channel_user_id")
                not in {command.message.sender_channel_user_id, self._agent_channel_user_id}
                for mention in mentions
            )
        ):
            return True
        return not (
            addressed_to_agent(command.content, self._agent_channel_user_id)
            or detect_teaching(body) is not None
        )

    async def _observe_names(self, command: ReceiveEventCommand) -> None:
        message = command.message
        if message is None or self._naming is None:
            return
        if (
            self._agent_channel_user_id
            and message.sender_channel_user_id == self._agent_channel_user_id
        ):
            # 她自己说的话不算"别人怎么称呼自己"：她的昵称会把自己的名字
            # 教给自己，还会让"她说的每句话都提到某人"污染别名表。
            return
        mentions = command.content.get("mentions")
        await self._naming.observe(
            NamingObservation(
                tenant_id=command.record.tenant_id,
                channel_type=command.record.channel_type,
                channel_instance_id=command.record.channel_instance_id,
                message_id=message.message_id,
                sender_channel_user_id=message.sender_channel_user_id,
                occurred_at=message.occurred_at,
                text=text_of(command.content) or "",
                mention_channel_user_ids=tuple(
                    str(item.get("channel_user_id"))
                    for item in mentions or ()
                    if isinstance(item, Mapping) and item.get("channel_user_id")
                ),
                display_name=command.sender_display_name,
            )
        )

    def _is_pending_question(self, command: ReceiveEventCommand) -> bool:
        message = command.message
        if (
            command.conversation_kind is not ConversationKind.GROUP
            or message is None
            or not self._conversation_segments_enabled
            or not self._agent_channel_user_id
            or message.sender_channel_user_id == self._agent_channel_user_id
        ):
            return False
        if group_control(_event_text(command.content)) is not None or _is_nudge_event(
            command.content
        ):
            return False
        mentions = command.content.get("mentions")
        mentioned = isinstance(mentions, list) and any(
            isinstance(item, dict) and item.get("channel_user_id") == self._agent_channel_user_id
            for item in mentions
        )
        parts = command.content.get("parts")
        quoted = isinstance(parts, list) and any(
            isinstance(part, dict)
            and part.get("type") == "quote"
            and part.get("quoted_sender_id") == self._agent_channel_user_id
            for part in parts
        )
        return mentioned or quoted


def _event_text(content: Mapping[str, Any]) -> str:
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    return " ".join(
        part["text"].strip()
        for part in parts
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
        and part["text"].strip()
    )


def _is_nudge_event(content: Mapping[str, Any]) -> bool:
    parts = content.get("parts")
    return isinstance(parts, list) and any(
        isinstance(part, dict)
        and part.get("type") == "system"
        and part.get("event") == "message.patted"
        for part in parts
    )
