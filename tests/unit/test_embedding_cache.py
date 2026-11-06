"""Embedding 缓存的单元测试。

要证的就一件事：**同一段文字不会被嵌入两次**，同时不引入两个新问题——
缓存命中后返回的顺序错乱，以及无界增长。

第二条容易被忽略：缓存返回的是"按请求顺序拼回来的向量"，一旦顺序错位，
下游拿到的是"文本 A 配向量 B"，症状只是"检索不太准"。
"""

from __future__ import annotations

import pytest

from nexus.shared.application.embedding import (
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingUsage,
)
from nexus.shared.application.embedding_cache import (
    DEFAULT_MAX_ENTRIES,
    CachingEmbeddingProvider,
)

DIM = 4


class Counting:
    """记录每次真实调用收到的文本。"""

    def __init__(self) -> None:
        self.batches: list[tuple[str, ...]] = []

    @property
    def model_id(self) -> str:
        return "fake"

    @property
    def model_revision(self) -> str:
        return "r1"

    @property
    def dimension(self) -> int:
        return DIM

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        self.batches.append(request.inputs)
        return EmbeddingResponse(
            vectors=tuple(self._vector_for(text) for text in request.inputs),
            model_id=self.model_id,
            model_revision=self.model_revision,
            dimension=DIM,
            usage=EmbeddingUsage(input_tokens=len(request.inputs)),
        )

    def _vector_for(self, text: str) -> tuple[float, ...]:
        seed = sum(ord(char) for char in text) % 97
        return tuple(float(seed + index) for index in range(DIM))


async def test_second_call_for_same_text_hits_the_cache() -> None:
    """同一条新消息会被嵌两次（一次当召回查询、一次当待索引内容），
    只该真花一次钱。
    """
    inner = Counting()
    cache = CachingEmbeddingProvider(inner)

    first = await cache.embed(EmbeddingRequest(inputs=("我最近在学摄影",)))
    second = await cache.embed(EmbeddingRequest(inputs=("我最近在学摄影",)))

    assert len(inner.batches) == 1
    assert first.vectors == second.vectors
    assert cache.stats.hits == 1


async def test_batch_keeps_input_order_across_partial_cache_hits() -> None:
    """部分命中时最容易出顺序错位：命中与未命中的结果必须回到原来的位置。"""
    inner = Counting()
    cache = CachingEmbeddingProvider(inner)
    await cache.embed(EmbeddingRequest(inputs=("文本B",)))

    response = await cache.embed(EmbeddingRequest(inputs=("文本A", "文本B", "文本C")))

    assert inner.batches[-1] == ("文本A", "文本C"), "只有未命中的才该送出去"
    assert response.vectors[1] == inner._vector_for("文本B")
    assert response.vectors[0] == inner._vector_for("文本A")
    assert response.vectors[2] == inner._vector_for("文本C")


async def test_full_cache_hit_makes_no_call() -> None:
    inner = Counting()
    cache = CachingEmbeddingProvider(inner)
    await cache.embed(EmbeddingRequest(inputs=("甲", "乙")))

    response = await cache.embed(EmbeddingRequest(inputs=("乙", "甲")))

    assert len(inner.batches) == 1
    assert response.vectors[0] == inner._vector_for("乙")
    assert response.vectors[1] == inner._vector_for("甲")
    assert response.attempt_count == 0


async def test_different_models_do_not_share_vectors() -> None:
    """换模型后同一段文本的向量完全不同，混用会让相似度彻底失去意义。"""
    inner = Counting()
    cache = CachingEmbeddingProvider(inner)
    await cache.embed(EmbeddingRequest(inputs=("同一句话",), model="model-a"))
    await cache.embed(EmbeddingRequest(inputs=("同一句话",), model="model-b"))

    assert len(inner.batches) == 2


async def test_cache_is_bounded() -> None:
    """无界缓存就是内存泄漏，必须淘汰。"""
    inner = Counting()
    cache = CachingEmbeddingProvider(inner, max_entries=3)

    for index in range(10):
        await cache.embed(EmbeddingRequest(inputs=(f"第{index}句",)))

    assert cache.stats.stored == 3


async def test_evicted_entry_is_recomputed() -> None:
    inner = Counting()
    cache = CachingEmbeddingProvider(inner, max_entries=2)
    await cache.embed(EmbeddingRequest(inputs=("甲",)))
    await cache.embed(EmbeddingRequest(inputs=("乙",)))
    await cache.embed(EmbeddingRequest(inputs=("丙",)))  # 淘汰"甲"

    await cache.embed(EmbeddingRequest(inputs=("甲",)))

    assert inner.batches[-1] == ("甲",)


async def test_empty_input_makes_no_entry() -> None:
    """空输入不该在缓存里留下任何东西。

    真实 provider 对空输入本来就短路不发请求（见
    ``SiliconFlowEmbeddingProvider.embed``），所以这里只断言缓存层自己
    不记账——重复断言"没发请求"会变成测假实现的行为。
    """
    inner = Counting()
    cache = CachingEmbeddingProvider(inner)

    response = await cache.embed(EmbeddingRequest(inputs=()))

    assert response.vectors == ()
    assert cache.stats.stored == 0
    assert cache.stats.misses == 0


def test_zero_capacity_is_rejected() -> None:
    with pytest.raises(ValueError):
        CachingEmbeddingProvider(Counting(), max_entries=0)


def test_default_capacity_is_finite() -> None:
    """默认值必须是有界常量，不能是"无限"。"""
    assert 0 < DEFAULT_MAX_ENTRIES <= 4096


def test_provider_identity_is_forwarded() -> None:
    """model_id / model_revision / dimension 必须透传：
    索引写入要用它们，包一层后如果变成包装器自己的值，入库的模型身份就错了。
    """
    cache = CachingEmbeddingProvider(Counting())

    assert cache.model_id == "fake"
    assert cache.model_revision == "r1"
    assert cache.dimension == DIM
