"""Embedding 调用 Port。

约束（与 ``LlmProvider`` 同一套思路，见 DR-002 / DR-004）：

* 业务代码只认识本模块，不 import 任何供应商 SDK；
* **模型身份是一等公民**：``model_id`` + ``model_revision`` 与向量一起入库，
  否则模型升级后新旧向量混在一个索引里、相似度不可比，却看不出问题；
* 失败必须可区分"可重试"与"不可重试"。**额度不足属于不可重试**——
  重试一万次余额也不会变多，只会把日志刷满。

为什么 ``model_id`` 挂在 provider 上而不是让调用方传：索引写入要用它，
若从配置里另取一份，配置与实际调用可以悄悄不一致，而这种不一致只在
"检索结果莫名其妙变差"时才被发现。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

#: bge-m3 的向量维度，也是 ``embeddings`` 表的固定列宽。
DEFAULT_EMBEDDING_DIM = 1024


@dataclass(frozen=True, kw_only=True)
class EmbeddingUsage:
    input_tokens: int = 0


@dataclass(frozen=True, kw_only=True)
class EmbeddingRequest:
    """批量嵌入。``inputs`` 一次性提交，减少往返。"""

    inputs: tuple[str, ...]
    model: str = ""


@dataclass(frozen=True, kw_only=True)
class EmbeddingResponse:
    vectors: tuple[tuple[float, ...], ...]
    """与 ``request.inputs`` 一一对应，顺序必须保持。"""

    model_id: str
    model_revision: str
    dimension: int
    usage: EmbeddingUsage = EmbeddingUsage()
    latency_ms: int = 0
    attempt_count: int = 1

    def __post_init__(self) -> None:
        for vector in self.vectors:
            if len(vector) != self.dimension:
                raise ValueError(f"向量维度不一致：期望 {self.dimension}，实际 {len(vector)}")


class EmbeddingCallError(RuntimeError):
    """调用失败。``retryable`` 决定上层是否退避重试。"""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        status: int | None = None,
        attempt_count: int = 1,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status = status
        self.attempt_count = attempt_count


@runtime_checkable
class IEmbeddingProvider(Protocol):
    @property
    def model_id(self) -> str: ...

    @property
    def model_revision(self) -> str: ...

    @property
    def dimension(self) -> int: ...

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse: ...
