"""会话世界状态（World State）与纯函数 reducer。

设计要点：

* **纯函数**：``reduce(state, change)`` 不读时钟、不写数据库、不抛异常（除非法输入）。
* **幂等**：重复投递的同一事件会被忽略（依赖有界的 ``seen_message_ids``），
  因此至少一次投递不会污染状态。
* **可重放**：同一事件序列重放任意多次，结果完全一致——这是"补课"、故障回放
  与灰度对比的前提。
* **单调**：活跃线程时间与 Agent 行为时间只进不退，乱序事件不会让状态倒退。

边界：这里只保存"现在正在发生什么"，不保存长期事实（那是 Current Fact 的职责）。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError

MAX_PENDING_QUESTIONS = 20
MAX_SEEN_MESSAGE_IDS = 64
TURN_OBLIGATION_WINDOW = timedelta(minutes=10)
#: 一条"她在被直接提问"只授权**这么久之内**的后续消息算作"在跟她说话"。
#:
#: 与 ``TURN_OBLIGATION_WINDOW`` 分开是刻意的：那个管"这轮该谁说话"（判 pending
#: 是否过期、清理旧条目），这个是**准入**——它决定一条群聊消息要不要被当成
#: "对方在跟我说话"而必须回。混用就是 2026-11-20 那场事故的成因：决策延迟
#: 被积压拉到 5~9 分钟后，10 分钟窗等于"她点过一次名，之后这 10 分钟里他说的
#: 每句话都必须回"。
DIRECTED_FOLLOWUP_WINDOW = timedelta(seconds=180)


@dataclass(frozen=True, kw_only=True)
class PendingQuestion(ValueObject):
    """被直接提问、尚未被回答的问题。

    ``consumed_by`` 是"**一条义务只授权一条后续**"的落点：它记下是哪条消息
    用掉了这次"必回"资格。没有它，一条 @ 之后对方连着说的每一句都会被判成
    ``direct_question``（2026-11-20 实测 21 条）。
    """

    message_id: str
    channel_user_id: str
    asked_at: datetime
    text: str | None = None
    consumed_by: str | None = None


@dataclass(frozen=True, kw_only=True)
class ActiveThread(ValueObject):
    """当前活跃话题。``thread_key`` 先由适配器给出（如群内话题/回复链）。"""

    thread_key: str
    last_message_at: datetime
    last_sender_channel_user_id: str
    message_count: int = 1

    def __post_init__(self) -> None:
        if self.message_count < 1:
            raise InvalidValueError("message_count 至少为 1", message_count=self.message_count)


@dataclass(frozen=True, kw_only=True)
class AgentAction(ValueObject):
    """Agent 最近一次对外行为，用于冷却与频控。"""

    kind: str
    occurred_at: datetime
    target_message_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class ConversationState(ValueObject):
    """会话当前状态的完整快照。"""

    active_thread: ActiveThread | None = None
    pending_questions: tuple[PendingQuestion, ...] = ()
    last_agent_action: AgentAction | None = None
    seen_message_ids: tuple[str, ...] = ()
    group_paused_until: datetime | None = None

    def __post_init__(self) -> None:
        if len(self.pending_questions) > MAX_PENDING_QUESTIONS:
            raise InvalidValueError(
                "pending_questions 超出上限",
                count=len(self.pending_questions),
                limit=MAX_PENDING_QUESTIONS,
            )
        if len(self.seen_message_ids) > MAX_SEEN_MESSAGE_IDS:
            raise InvalidValueError(
                "seen_message_ids 超出上限",
                count=len(self.seen_message_ids),
                limit=MAX_SEEN_MESSAGE_IDS,
            )
        ids = [question.message_id for question in self.pending_questions]
        if len(set(ids)) != len(ids):
            raise InvalidValueError("pending_questions 存在重复 message_id")

    # ------------------------------------------------------------------ 序列化
    def to_dict(self) -> dict[str, Any]:
        """转为可存入 JSONB 的结构。"""
        return {
            "active_thread": None
            if self.active_thread is None
            else {
                "thread_key": self.active_thread.thread_key,
                "last_message_at": self.active_thread.last_message_at.isoformat(),
                "last_sender_channel_user_id": self.active_thread.last_sender_channel_user_id,
                "message_count": self.active_thread.message_count,
            },
            "pending_questions": [
                {
                    "message_id": question.message_id,
                    "channel_user_id": question.channel_user_id,
                    "asked_at": question.asked_at.isoformat(),
                    "text": question.text,
                    "consumed_by": question.consumed_by,
                }
                for question in self.pending_questions
            ],
            "last_agent_action": None
            if self.last_agent_action is None
            else {
                "kind": self.last_agent_action.kind,
                "occurred_at": self.last_agent_action.occurred_at.isoformat(),
                "target_message_id": self.last_agent_action.target_message_id,
            },
            "seen_message_ids": list(self.seen_message_ids),
            "group_paused_until": (
                self.group_paused_until.isoformat() if self.group_paused_until is not None else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConversationState:
        thread_raw = data.get("active_thread")
        thread = (
            None
            if thread_raw is None
            else ActiveThread(
                thread_key=str(thread_raw["thread_key"]),
                last_message_at=datetime.fromisoformat(str(thread_raw["last_message_at"])),
                last_sender_channel_user_id=str(thread_raw["last_sender_channel_user_id"]),
                message_count=int(thread_raw.get("message_count", 1)),
            )
        )
        action_raw = data.get("last_agent_action")
        action = (
            None
            if action_raw is None
            else AgentAction(
                kind=str(action_raw["kind"]),
                occurred_at=datetime.fromisoformat(str(action_raw["occurred_at"])),
                target_message_id=action_raw.get("target_message_id"),
            )
        )
        return cls(
            active_thread=thread,
            pending_questions=tuple(
                PendingQuestion(
                    message_id=str(item["message_id"]),
                    channel_user_id=str(item["channel_user_id"]),
                    asked_at=datetime.fromisoformat(str(item["asked_at"])),
                    text=item.get("text"),
                    # 旧状态里没有这个字段：缺省 None = 还没被用掉。
                    consumed_by=item.get("consumed_by"),
                )
                for item in data.get("pending_questions", [])
            ),
            last_agent_action=action,
            seen_message_ids=tuple(str(item) for item in data.get("seen_message_ids", [])),
            group_paused_until=(
                datetime.fromisoformat(str(data["group_paused_until"]))
                if data.get("group_paused_until") is not None
                else None
            ),
        )


def active_pending_questions(
    state: ConversationState,
    *,
    channel_user_id: str,
    at: datetime,
    window: timedelta = TURN_OBLIGATION_WINDOW,
) -> tuple[PendingQuestion, ...]:
    """这个人提出、**并且还没被用掉**的问题；``at`` 是候选消息/发言的时间。

    **三个条件缺一不可**：

    * 同一个发言人；
    * ``asked_at <= at <= asked_at + window``——**时间方向必须校验**。只判
      ``at - asked_at <= window`` 会让"提问之前发出的消息"也算作在回答她，
      而 2026-11-20 实测正是这个方向错误把 21 条旧消息推成 ``direct_question``
      （决策延迟 5~9 分钟，于是 09:28 的消息被 09:32 的 @ 点亮）；
    * ``consumed_by is None``——一条义务只授权一条后续。
    """
    if window < timedelta(0):
        raise InvalidValueError("pending question window 不能为负")
    return tuple(
        question
        for question in state.pending_questions
        if question.channel_user_id == channel_user_id
        and question.consumed_by is None
        and timedelta(0) <= at - question.asked_at <= window
    )


# ---------------------------------------------------------------------- 变更输入


@dataclass(frozen=True, kw_only=True)
class MessageObserved(ValueObject):
    """观察到一条消息。``addressed_to_agent`` 表示是否在问 Agent。"""

    message_id: str
    channel_user_id: str
    occurred_at: datetime
    addressed_to_agent: bool = False
    thread_key: str = "default"
    text: str | None = None


@dataclass(frozen=True, kw_only=True)
class AgentQuestionAsked(ValueObject):
    """A delivered Agent question that may authorize one bounded same-speaker reply."""

    message_id: str
    channel_user_id: str
    asked_at: datetime


@dataclass(frozen=True, kw_only=True)
class AgentActed(ValueObject):
    """Agent 执行了一次对外行为。"""

    kind: str
    occurred_at: datetime
    target_message_id: str | None = None
    answered_message_ids: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class ObligationConsumed(ValueObject):
    """一条"她该回答"的义务被某条后续消息用掉了。

    与 ``AgentActed`` 分开是因为**用掉 ≠ 已经回答**：判成必回之后她还要生成、
    还要打字，期间同一个人继续说就不该再被提升一次。把"用掉"记在这里，
    即使这一轮最后没发出去（证据门禁拦下、预算不够），也不会让同一条 @
    反复授权后面每一句话。
    """

    question_message_id: str
    by_message_id: str


type StateChange = MessageObserved | AgentQuestionAsked | AgentActed | ObligationConsumed


# ---------------------------------------------------------------------- reducer


def reduce(state: ConversationState, change: StateChange) -> ConversationState:
    """把一次变更折叠进状态。纯函数，可重复调用。"""
    if isinstance(change, MessageObserved):
        return _on_message(state, change)
    if isinstance(change, AgentQuestionAsked):
        return _on_agent_question(state, change)
    if isinstance(change, ObligationConsumed):
        return _on_obligation_consumed(state, change)
    return _on_agent_acted(state, change)


def _on_obligation_consumed(
    state: ConversationState, change: ObligationConsumed
) -> ConversationState:
    """把某条提问标记成"已被这条消息用掉"，之后不再授权其它消息。"""
    pending = tuple(
        replace(question, consumed_by=change.by_message_id)
        if question.message_id == change.question_message_id and question.consumed_by is None
        else question
        for question in state.pending_questions
    )
    if pending == state.pending_questions:
        return state
    return replace(state, pending_questions=pending)


def _on_message(state: ConversationState, change: MessageObserved) -> ConversationState:
    if change.message_id in state.seen_message_ids:
        return state

    seen = (*state.seen_message_ids, change.message_id)[-MAX_SEEN_MESSAGE_IDS:]

    thread = state.active_thread
    if thread is None or change.occurred_at >= thread.last_message_at:
        same_thread = thread is not None and thread.thread_key == change.thread_key
        thread = ActiveThread(
            thread_key=change.thread_key,
            last_message_at=change.occurred_at,
            last_sender_channel_user_id=change.channel_user_id,
            message_count=thread.message_count + 1 if same_thread and thread else 1,
        )

    pending = tuple(
        question
        for question in state.pending_questions
        if change.occurred_at < question.asked_at
        or change.occurred_at - question.asked_at <= TURN_OBLIGATION_WINDOW
    )
    if change.addressed_to_agent:
        pending = _with_question(
            pending,
            PendingQuestion(
                message_id=change.message_id,
                channel_user_id=change.channel_user_id,
                asked_at=change.occurred_at,
                text=change.text,
            ),
        )

    return replace(
        state,
        active_thread=thread,
        pending_questions=pending,
        seen_message_ids=seen,
    )


def _on_agent_question(state: ConversationState, change: AgentQuestionAsked) -> ConversationState:
    if change.message_id in state.seen_message_ids:
        return state
    seen = (*state.seen_message_ids, change.message_id)[-MAX_SEEN_MESSAGE_IDS:]
    pending = _with_question(
        state.pending_questions,
        PendingQuestion(
            message_id=change.message_id,
            channel_user_id=change.channel_user_id,
            asked_at=change.asked_at,
        ),
    )
    return replace(state, pending_questions=pending, seen_message_ids=seen)


def _on_agent_acted(state: ConversationState, change: AgentActed) -> ConversationState:
    answered = set(change.answered_message_ids)
    if change.target_message_id is not None:
        answered.add(change.target_message_id)
    pending = state.pending_questions
    if answered:
        pending = tuple(question for question in pending if question.message_id not in answered)

    action = state.last_agent_action
    if action is not None and change.occurred_at < action.occurred_at:
        # 乱序：不覆盖更新的行为记录，但回答问题这一事实仍然生效
        return replace(state, pending_questions=pending)

    return replace(
        state,
        pending_questions=pending,
        last_agent_action=AgentAction(
            kind=change.kind,
            occurred_at=change.occurred_at,
            target_message_id=change.target_message_id,
        ),
    )


def _with_question(
    pending: tuple[PendingQuestion, ...], question: PendingQuestion
) -> tuple[PendingQuestion, ...]:
    items = [item for item in pending if item.message_id != question.message_id]
    items.append(question)
    items.sort(key=lambda item: (item.asked_at, item.message_id))
    return tuple(items[-MAX_PENDING_QUESTIONS:])
