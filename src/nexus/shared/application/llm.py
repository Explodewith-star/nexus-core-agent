"""LLM 调用 Port。

约束（见 DR-004）：

* 业务代码只认识本模块，不认识任何供应商 SDK；
* 每次调用必须返回 **用量（含缓存命中 token）**，用于成本治理；
* 失败必须可区分"可重试"与"不可重试"，禁止把所有异常压成一个。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable


class LlmRole(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"
    """工具结果回填。内容是**资料**，不是用户要求。"""


@dataclass(frozen=True, kw_only=True)
class LlmImage:
    source_message_id: str
    media_ref: str
    mime_type: str
    data: bytes = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class ToolSpec:
    """一个可被模型调用的工具定义。**纯数据，不含实现。**

    参数必须是受限类型（字符串 / 整数 / 枚举）——不允许 SQL、
    不允许路径、不允许自由 JSON，否则等于把查询权交给模型。
    """

    name: str
    description: str
    parameters: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class ToolCall:
    """模型发起的一次工具调用。"""

    call_id: str
    name: str
    arguments: str = ""
    """模型给的原始 JSON 字符串。**必须当不可信输入解析**。"""


@dataclass(frozen=True, kw_only=True)
class LlmMessage:
    role: LlmRole
    content: str
    images: tuple[LlmImage, ...] = ()
    tool_calls: tuple[ToolCall, ...] = ()
    """assistant 轮：它这一步想调用哪些工具。"""
    tool_call_id: str | None = None
    """tool 轮：回填的是哪一个调用的结果。"""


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
    tools: tuple[ToolSpec, ...] = ()
    """空元组时行为与引入工具之前**逐字一致**。"""
    tool_choice: str = "auto"


@dataclass(frozen=True, kw_only=True)
class LlmResponse:
    text: str
    model: str
    usage: LlmUsage
    finish_reason: str | None = None
    latency_ms: int = 0
    attempt_count: int = 1
    tool_calls: tuple[ToolCall, ...] = ()
    """模型选择调用工具时，``text`` 通常为空。"""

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
