"""应用层 Result 类型。

约定：应用层不把领域异常抛给接口层，而是返回 ``Result``；
接口层按 ``DomainError.http_status`` 映射响应。这样异常不会横穿分层边界。
"""

from __future__ import annotations

from dataclasses import dataclass

type Result[T, E] = Ok[T] | Err[E]


@dataclass(frozen=True, slots=True)
class Ok[T]:
    value: T

    @property
    def is_ok(self) -> bool:
        return True


@dataclass(frozen=True, slots=True)
class Err[E]:
    error: E

    @property
    def is_ok(self) -> bool:
        return False
