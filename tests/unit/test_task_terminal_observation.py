"""生成失败 / 超时的消息仍然要观察。

2026-11-23 的真机事故：群里那条介绍「这是萝莉，你可以叫他少萝 @茶云」正好
赶上生成失败（`retry_exhausted`），而观察任务只在生成成功时才登记，
于是整条消息的事实、别名、相识时间线全部消失——用户看到的是
"介绍过的人第二天就不认识"。

这里用假 session 守住"哪条路径会补观察、哪条不会"，
不需要连库（集成测试会 TRUNCATE 真实库，不能随手跑）。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nexus.modules.conversation.domain.tasks import TaskState
from nexus.modules.conversation.infrastructure.task_models import ConversationTaskRow
from nexus.modules.conversation.infrastructure.task_queue import SqlTaskRepository

NOW = datetime(2026, 11, 23, 14, 6, 33, tzinfo=UTC)


class FakeSession:
    def __init__(self, *, has_decision: bool = False) -> None:
        self.statements: list[Any] = []
        self.has_decision = has_decision

    async def execute(self, statement: Any) -> None:
        self.statements.append(statement)

    def add(self, row: Any) -> None:
        self.statements.append(row)

    async def flush(self) -> None:
        return None

    async def scalar(self, _statement: Any) -> Any:
        # `_has_decision` 用 scalar 查聊天动作；这里只关心"有没有"。
        return 1 if self.has_decision else None

    def tables(self) -> list[str]:
        names: list[str] = []
        for statement in self.statements:
            table = getattr(statement, "table", None)
            if table is not None:
                names.append(str(table))
        return names


def chat_task(state: str = "leased") -> ConversationTaskRow:
    return ConversationTaskRow(
        task_id="task-1",
        tenant_id="t1",
        conversation_id="c-group-1",
        source_message_id="c-group-1:23241",
        task_kind="reply",
        pool="chat",
        input_version=0,
        occurred_at=NOW,
        channel_sequence=23241,
        available_at=NOW - timedelta(minutes=1),
        deadline_at=NOW + timedelta(minutes=30),
        state=state,
        attempt=1,
        max_attempts=3,
        priority=0,
    )


@pytest.mark.parametrize(
    ("state", "reason"),
    ((TaskState.FAILED, "retry_exhausted"), (TaskState.FAILED, "generation_failed")),
)
async def test_terminal_chat_failure_schedules_observation(state: TaskState, reason: str) -> None:
    session = FakeSession()
    repository = SqlTaskRepository(session)  # type: ignore[arg-type]
    row = chat_task()

    await repository._terminal(row, NOW, state, reason)

    assert row.state == state
    assert row.terminal_reason == reason
    assert "conversation_tasks" in session.tables()


async def test_expired_chat_task_also_schedules_observation() -> None:
    session = FakeSession()
    repository = SqlTaskRepository(session)  # type: ignore[arg-type]
    row = chat_task()

    await repository._terminal(row, NOW, TaskState.EXPIRED, "task_expired")

    assert "conversation_tasks" in session.tables()


async def test_successful_chat_completion_does_not_double_schedule() -> None:
    """成功路径的观察由 produce 侧登记，这里再登记一次就是双份抽取（双份钱）。"""
    session = FakeSession(has_decision=True)
    repository = SqlTaskRepository(session)  # type: ignore[arg-type]
    row = chat_task()

    await repository._terminal(row, NOW, TaskState.COMPLETED, "completed")

    assert session.tables() == []


async def test_enhancement_failure_does_not_schedule_more_work() -> None:
    """观察任务自己失败时不能再给自己排一个，否则是一条无限重试链。"""
    session = FakeSession()
    repository = SqlTaskRepository(session)  # type: ignore[arg-type]
    row = chat_task()
    row.pool = "enhancement"
    row.task_kind = "observe_message"

    await repository._terminal(row, NOW, TaskState.FAILED, "retry_exhausted")

    assert session.tables() == []
