"""Carry a response-specific final check through the synchronous sender paths."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nexus_channel_wechat.sender import SendResult

before_submit: ContextVar[Callable[[], SendResult | None] | None] = ContextVar(
    "before_submit", default=None
)


def check_submission() -> SendResult | None:
    guard = before_submit.get()
    return guard() if guard is not None else None


@contextmanager
def submission_guard(guard: Callable[[], SendResult | None] | None) -> Iterator[None]:
    token = before_submit.set(guard)
    try:
        yield
    finally:
        before_submit.reset(token)
