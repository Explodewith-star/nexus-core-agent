"""Rerank 调用 Port。

分界线（选型文档 §12「使用边界」）：**reranker 只改善排序**，不负责权限、
事实确认和时间有效性。所以调用方必须先用硬过滤（租户、会话、敏感级）把候选
集收窄，再把剩下的交给它排序；排序之后仍要走证据核验。

把这条写成文档而不是靠自觉，是因为"让 reranker 兜底做过滤"看起来能省一次
查询，实际会把不该给这个人的内容排到前面。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True, kw_only=True)
class RerankDocument:
    doc_id: str
    text: str


@dataclass(frozen=True, kw_only=True)
class RerankRequest:
    query: str
    documents: tuple[RerankDocument, ...]
    model: str = ""
    top_n: int | None = None


@dataclass(frozen=True, kw_only=True)
class RerankHit:
    doc_id: str
    score: float


@dataclass(frozen=True, kw_only=True)
class RerankResponse:
    hits: tuple[RerankHit, ...]
    attempt_count: int


class RerankCallError(RuntimeError):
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
class IRerankerProvider(Protocol):
    @property
    def model_id(self) -> str: ...

    async def rerank(self, request: RerankRequest) -> RerankResponse:
        """按相关性降序返回；可以少于 ``documents`` 的数量。

        返回的 ``doc_id`` 必须是入参里出现过的值——调用方靠它回查原文，
        凭空造出来的 id 会让上层拿到空文本。
        """
        ...
