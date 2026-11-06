"""LLM 调用 Port。

约束（见 DR-004）：

* 业务代码只认识本模块，不认识任何供应商 SDK；
* 每次调用必须返回 **用量（含缓存命中 token）**，用于成本治理；
* 失败必须可区分"可重试"与"不可重试"，禁止把所有异常压成一个。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, runtime_checkable


class LlmRole(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


@dataclass(frozen=True, kw_only=True)
class LlmImage:
    source_message_id: str
    media_ref: str
    mime_type: str
    data: bytes = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class LlmMessage:
    role: LlmRole
    content: str
    images: tuple[LlmImage, ...] = ()


@dataclass(frozen=True, kw_only=True)
class LlmUsage:
    """用量。

    ``cached_tokens`` 对应上下文缓存命中部分——它按 1/50 计价，
    是评估"前缀是否真正稳定"的唯一硬指标。
    """

    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0

    @property
    def cache_hit_ratio(self) -> float:
        if self.input_tokens <= 0:
            return 0.0
        return self.cached_tokens / self.input_tokens


@dataclass(frozen=True, kw_only=True)
class LlmRequest:
    model: str
    messages: tuple[LlmMessage, ...]
    temperature: float = 1.0
    max_output_tokens: int | None = None
    json_mode: bool = False


@dataclass(frozen=True, kw_only=True)
class LlmResponse:
    text: str
    model: str
    usage: LlmUsage
    finish_reason: str | None = None
    latency_ms: int = 0
    attempt_count: int = 1

    def __post_init__(self) -> None:
        if self.attempt_count < 1:
            raise ValueError("attempt_count 至少为 1")


class LlmCallError(RuntimeError):
    """调用失败。``retryable`` 决定上层是否退避重试。"""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        status: int | None = None,
        attempt_count: int = 1,
    ) -> None:
        if attempt_count < 0:
            raise ValueError("attempt_count 不能为负")
        super().__init__(message)
        self.retryable = retryable
        self.status = status
        self.attempt_count = attempt_count


@runtime_checkable
class LlmProvider(Protocol):
    async def complete(self, request: LlmRequest) -> LlmResponse: ...
