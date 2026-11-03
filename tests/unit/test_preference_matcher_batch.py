from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from nexus.modules.conversation.infrastructure.preference import EmbeddingPreferenceMatcher
from nexus.shared.application.embedding import EmbeddingRequest, EmbeddingResponse


@dataclass
class FakeEmbeddingProvider:
    vectors: tuple[tuple[float, ...], ...]
    requests: list[EmbeddingRequest] = field(default_factory=list)

    @property
    def model_id(self) -> str:
        return "test"

    @property
    def model_revision(self) -> str:
        return "test"

    @property
    def dimension(self) -> int:
        return 2

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        self.requests.append(request)
        return EmbeddingResponse(
            vectors=self.vectors,
            model_id=self.model_id,
            model_revision=self.model_revision,
            dimension=self.dimension,
        )


async def test_score_groups_batch_keeps_text_vectors_separate_in_one_request() -> None:
    provider = FakeEmbeddingProvider(vectors=((0.0, 1.0), (1.0, 0.0), (1.0, 0.0)))
    matcher = EmbeddingPreferenceMatcher(provider)

    scores = await matcher.score_groups_batch(
        texts=("无关话题", "天气冷想吃火锅"),
        groups={"hotpot": ("火锅",)},
    )

    assert provider.requests[0].inputs == ("无关话题", "天气冷想吃火锅", "火锅")
    assert scores[0].get("hotpot", 0.0) == pytest.approx(0.0)
    assert scores[1]["hotpot"] == pytest.approx(1.0)
