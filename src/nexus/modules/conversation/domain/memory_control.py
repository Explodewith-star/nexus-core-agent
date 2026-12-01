"""Explicit, turn-scoped memory controls."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

_CLAUSES = re.compile(r"[，,。.!！；;：:、\n]+")
_WRITE = frozenset({"这次别记", "这次不要记", "这轮别记", "这轮不要记", "这一轮别记"})
_READ = frozenset({"这次别用旧记忆", "这次不要用旧记忆", "这轮别用旧记忆", "这一轮别用旧记忆"})


class GroupLearningCommand(StrEnum):
    STATUS = "查看本群记忆策略"
    PAUSE = "退出本群记忆学习"
    RESUME = "恢复本群记忆学习"


def group_learning_command(text: str) -> GroupLearningCommand | None:
    body = text.strip().rstrip("。！!").strip()
    return next((command for command in GroupLearningCommand if command.value == body), None)


@dataclass(frozen=True, slots=True)
class MemoryControl:
    stop_write: bool = False
    stop_read: bool = False
    command_only: bool = False


def memory_control(text: str) -> MemoryControl:
    clauses = tuple(part.strip() for part in _CLAUSES.split(text) if part.strip())
    start = 0
    stop_write = stop_read = False
    for clause in clauses:
        if clause in _WRITE:
            stop_write = True
        elif clause in _READ or (stop_write and clause in {"别用旧记忆", "也别用旧记忆"}):
            stop_read = True
        else:
            break
        start += 1
    return MemoryControl(stop_write, stop_read, bool(start) and start == len(clauses))


def addressed_to_agent(content: Mapping[str, Any], agent_id: str) -> bool:
    if not agent_id:
        return False
    mentions = content.get("mentions")
    parts = content.get("parts")
    return (
        isinstance(mentions, list)
        and any(
            isinstance(value, Mapping) and value.get("channel_user_id") == agent_id
            for value in mentions
        )
    ) or (
        isinstance(parts, list)
        and any(
            isinstance(value, Mapping)
            and value.get("type") == "quote"
            and value.get("quoted_sender_id") == agent_id
            for value in parts
        )
    )
