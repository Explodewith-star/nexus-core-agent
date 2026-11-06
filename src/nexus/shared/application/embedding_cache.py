"""带缓存的 Embedding Provider。

为什么需要它：一条新消息会被嵌入**两次**——一次作为召回查询，一次作为
待索引的内容。同一个 ``(模型, 文本)`` 的向量是确定性的，为同一段文字付
两次钱没有任何理由。

为什么不做"跨请求共享的大缓存"：向量是有界资源（1024 维 float ≈ 8KB），
无界缓存就是内存泄漏。这里用固定容量的 LRU，满了淘汰最久未用的。

为什么缓存键包含模型身份：换模型后同一段文本的向量完全不同，
混用会让相似度彻底失去意义——这正是 ``embeddings.model_revision``
参与唯一约束的原因，同一套理由。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass

from nexus.shared.application.embedding import (
    EmbeddingRequest,
    EmbeddingResponse,
    IEmbeddingProvider,
)

#: 缓存条目上限。单条约 8KB，512 条约 4MB，对进程常驻内存是可接受的，
#: 而 512 条足以覆盖"一次对话里反复提及的那几件事"。
DEFAULT_MAX_ENTRIES = 512


@dataclass(frozen=True, kw_only=True)
class CacheStats:
    hits: int = 0
    misses: int = 0
    stored: int = 0

    @property
    def hit_ratio(self) -> float:
        total = self.hits + self.misses
        return 0.0 if total == 0 else self.hits / total


class CachingEmbeddingProvider:
    """``IEmbeddingProvider`` 的缓存装饰器。

    批量请求里逐条查缓存，只把未命中的送出去，最后按原顺序拼回来——
    调用方依赖"``vectors`` 与 ``inputs`` 一一对应"，顺序不能动。
    """

    def __init__(
        self,
        inner: IEmbeddingProvider,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ) -> None:
        if max_entries <= 0:
            raise ValueError("max_entries 必须为正")
        self._inner = inner
        self._max_entries = max_entries
        self._store: OrderedDict[tuple[str, str], tuple[float, ...]] = OrderedDict()
        self._hits = 0
        self._misses = 0

    @property
    def model_id(self) -> str:
        return self._inner.model_id

    @property
    def model_revision(self) -> str:
        return self._inner.model_revision

    @property
    def dimension(self) -> int:
        return self._inner.dimension

    @property
    def stats(self) -> CacheStats:
        return CacheStats(hits=self._hits, misses=self._misses, stored=len(self._store))

    def clear(self) -> None:
        self._store.clear()
        self._hits = 0
        self._misses = 0

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        if not request.inputs:
            return await self._inner.embed(request)

        model = request.model or self._inner.model_id
        keys = [(model, text) for text in request.inputs]

        resolved: list[tuple[float, ...] | None] = []
        missing: list[tuple[int, str]] = []
        for index, key in enumerate(keys):
            cached = self._store.get(key)
            if cached is None:
                resolved.append(None)
                missing.append((index, key[1]))
            else:
                self._store.move_to_end(key)
                self._hits += 1
                resolved.append(cached)

        if not missing:
            # 全部命中：不必发起调用，但响应里仍要带正确的模型身份。
            return EmbeddingResponse(
                vectors=tuple(vector for vector in resolved if vector is not None),
                model_id=model,
                model_revision=self._inner.model_revision,
                dimension=self._inner.dimension,
                attempt_count=0,
            )

        fresh = await self._inner.embed(
            EmbeddingRequest(inputs=tuple(text for _, text in missing), model=request.model)
        )
        self._misses += len(missing)
        for (position, _), vector in zip(missing, fresh.vectors, strict=True):
            resolved[position] = vector
            self._remember((model, keys[position][1]), vector)

        return EmbeddingResponse(
            vectors=tuple(vector for vector in resolved if vector is not None),
            model_id=fresh.model_id,
            model_revision=fresh.model_revision,
            dimension=fresh.dimension,
            usage=fresh.usage,
            latency_ms=fresh.latency_ms,
            attempt_count=fresh.attempt_count,
        )

    def _remember(self, key: tuple[str, str], vector: tuple[float, ...]) -> None:
        self._store[key] = vector
        self._store.move_to_end(key)
        while len(self._store) > self._max_entries:
            self._store.popitem(last=False)


__all__ = ["DEFAULT_MAX_ENTRIES", "CacheStats", "CachingEmbeddingProvider"]
