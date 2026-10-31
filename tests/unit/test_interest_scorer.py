"""兴趣分（W4）单测。

这里锁住三件事，每件错了都会让 Agent 在群里乱插嘴或干脆失灵：

1. 画像为空 → 0.0，**不许调用供应商**（"没有依据就猜"是最糟的方向）；
2. 余弦只取 [0, 1]，语义相反不该变成"很感兴趣"；
3. 嵌入失败 → 0.0，不能让一条兴趣分算不出来就拖垮整条消息。
"""

from __future__ import annotations

import pytest

from nexus.modules.conversation.infrastructure.interest import (
    EmbeddingInterestScorer,
    cosine,
)
from nexus.shared.application.embedding import (
    EmbeddingRequest,
    EmbeddingResponse,
    EmbeddingUsage,
)


class FakeEmbedding:
    """按输入的"是否相关"返回可控向量：相关 → 同向，无关 → 正交。"""

    def __init__(self, *, vectors: dict[str, tuple[float, ...]] | None = None) -> None:
        self.calls: list[EmbeddingRequest] = []
        self._vectors = vectors or {}
        self.fail: Exception | None = None

    @property
    def model_id(self) -> str:
        return "fake"

    @property
    def model_revision(self) -> str:
        return "v1"

    @property
    def dimension(self) -> int:
        return 2

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        self.calls.append(request)
        if self.fail is not None:
            raise self.fail
        vectors = tuple(self._vectors.get(item, (1.0, 0.0)) for item in request.inputs)
        return EmbeddingResponse(vectors=vectors, model_id="fake", model_revision="v1", dimension=2)


def test_cosine_of_identical_vectors_is_one() -> None:
    assert cosine((1.0, 0.0), (1.0, 0.0)) == pytest.approx(1.0)


def test_cosine_of_orthogonal_vectors_is_zero() -> None:
    assert cosine((1.0, 0.0), (0.0, 1.0)) == pytest.approx(0.0)


def test_cosine_with_mismatched_dimension_is_zero() -> None:
    """维度不一致说明模型换了：返回 0 而不是抛异常。"""
    assert cosine((1.0, 0.0), (1.0, 0.0, 0.0)) == 0.0


async def test_empty_profile_short_circuits_without_calling_provider() -> None:
    """画像为空时不猜，也不花一次嵌入调用。"""
    provider = FakeEmbedding()

    score = await EmbeddingInterestScorer(provider).score(text="想学摄影", terms=[])

    assert score == 0.0
    assert provider.calls == []


async def test_empty_text_short_circuits() -> None:
    provider = FakeEmbedding()

    score = await EmbeddingInterestScorer(provider).score(text="   ", terms=["摄影"])

    assert score == 0.0
    assert provider.calls == []


async def test_score_is_max_similarity_against_terms() -> None:
    provider = FakeEmbedding(
        vectors={
            "周末想去看展": (1.0, 0.0),
            "摄影": (0.0, 1.0),
            "艺术展": (1.0, 0.0),
        }
    )

    score = await EmbeddingInterestScorer(provider).score(
        text="周末想去看展", terms=["摄影", "艺术展"]
    )

    assert score == pytest.approx(1.0)


async def test_single_embedding_request_for_message_and_terms() -> None:
    """一次批量嵌入：分批只会多付往返。"""
    provider = FakeEmbedding()

    await EmbeddingInterestScorer(provider).score(text="聊点别的", terms=["摄影", "骑行"])

    assert len(provider.calls) == 1
    assert provider.calls[0].inputs == ("聊点别的", "摄影", "骑行")


async def test_negative_similarity_is_clamped_to_zero() -> None:
    provider = FakeEmbedding(vectors={"完全不相关": (-1.0, 0.0), "摄影": (1.0, 0.0)})

    score = await EmbeddingInterestScorer(provider).score(text="完全不相关", terms=["摄影"])

    assert score == 0.0


async def test_embedding_failure_yields_zero() -> None:
    """算不出来就当 0（不主动说话），而不是让整条消息失败。"""
    provider = FakeEmbedding()
    provider.fail = RuntimeError("额度不足")

    score = await EmbeddingInterestScorer(provider).score(text="聊点别的", terms=["摄影"])

    assert score == 0.0


async def test_terms_are_capped() -> None:
    provider = FakeEmbedding()

    await EmbeddingInterestScorer(provider, max_terms=2).score(
        text="消息", terms=["一", "二", "三", "四"]
    )

    assert provider.calls[0].inputs == ("消息", "一", "二")


async def test_usage_default_is_available() -> None:
    """``EmbeddingUsage`` 有默认值，测试里不需要每次构造。"""
    assert EmbeddingUsage().input_tokens == 0
