"""按偏好逐条打分的实现。

**为什么要"逐条打分取 max"，而不是把所有词塞进一个向量。**

三轮实测（见 P 系列文档 §0.1）：

| 做法 | 相关区间 | 不相关区间 | 空档 |
|---|---|---|---|
| 全部词塞一个重心（3 词） | 0.527~0.759 | 0.397~0.460 | 0.067 |
| 全部词塞一个重心（23 词） | 0.595~0.762 | 0.436~0.583 | **0.012** |
| 逐条打分取 max + 只用具体名词 | 0.590~0.801 | 0.465~0.534 | 0.056 |

第二行就是坑：**词加得越多，重心越糊**。一堆词平均下来的语义中心会
从"火锅/甜品"漂到"泛生活话题"，于是"看了部片子""这个月业绩目标"都能
拿到 0.58。真机上表现为「她什么话题都插嘴」，而排查方向会一路跑到
阈值、embedding 模型、配额上，很难回到"词表太宽"这个真因。

**一次请求嵌入全部输入**：消息 + 所有偏好的所有 topics。硅基流动按 token
计费，分批只会多付往返；而 ``CachingEmbeddingProvider`` 会让重复出现的
topics（同一个人的偏好反复被算）基本不花钱。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

import structlog

from nexus.shared.application.embedding import EmbeddingRequest, IEmbeddingProvider

LOGGER = structlog.get_logger(__name__)


def cosine(left: Sequence[float], right: Sequence[float]) -> float:
    """余弦相似度。维度不一致时返回 0（宁可沉默，不要炸链路）。"""
    if len(left) != len(right) or not left:
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norm_left = math.sqrt(sum(a * a for a in left))
    norm_right = math.sqrt(sum(b * b for b in right))
    if norm_left == 0.0 or norm_right == 0.0:
        return 0.0
    return dot / (norm_left * norm_right)


class EmbeddingPreferenceMatcher:
    """对每条偏好单独算相似度，返回 ``{pref_id: score}``。"""

    def __init__(self, provider: IEmbeddingProvider, *, max_topics: int = 40) -> None:
        if max_topics <= 0:
            raise ValueError("max_topics 必须为正")
        self._provider = provider
        self._max_topics = max_topics

    async def score_groups(
        self, *, text: str | None, groups: Mapping[str, Sequence[str]]
    ) -> dict[str, float]:
        return (await self.score_groups_batch(texts=(text,), groups=groups))[0]

    async def score_groups_batch(
        self, *, texts: Sequence[str | None], groups: Mapping[str, Sequence[str]]
    ) -> tuple[dict[str, float], ...]:
        scores_by_text: list[dict[str, float]] = [{} for _ in texts]
        text_inputs = [
            (index, text.strip()) for index, text in enumerate(texts) if text and text.strip()
        ]
        if not text_inputs or not groups:
            return tuple(scores_by_text)

        # 扁平化：[(pref_id, topic), ...]，同时守住总输入上限。
        flattened: list[tuple[str, str]] = []
        for pref_id, topics in groups.items():
            for topic in topics:
                cleaned = (topic or "").strip()
                if cleaned:
                    flattened.append((pref_id, cleaned))
                if len(flattened) >= self._max_topics:
                    break
            if len(flattened) >= self._max_topics:
                break
        if not flattened:
            return tuple(scores_by_text)

        inputs = (
            *(text for _, text in text_inputs),
            *(topic for _, topic in flattened),
        )
        try:
            response = await self._provider.embed(EmbeddingRequest(inputs=inputs))
        except Exception as exc:
            # 偏好分是增强项：算不出来就当"她不关心"（不主动说话），
            # 而不是让整条消息失败。
            LOGGER.warning(
                "preference.embed_failed",
                message_count=len(text_inputs),
                error=str(exc),
            )
            return tuple(scores_by_text)

        text_count = len(text_inputs)
        for text_vector_index, (result_index, _) in enumerate(text_inputs):
            if text_vector_index >= len(response.vectors):
                break
            message_vector = response.vectors[text_vector_index]
            scores = scores_by_text[result_index]
            for index, (pref_id, _) in enumerate(flattened, start=text_count):
                if index >= len(response.vectors):
                    break
                value = cosine(message_vector, response.vectors[index])
                # 余弦可能为负（语义相反），参与策略只接受 [0, 1]。
                clamped = max(0.0, min(1.0, value))
                # 每条消息对同一偏好取 topics 最大值，但绝不把多条消息
                # 合成一个向量中心，避免不同话题相互稀释。
                if clamped > scores.get(pref_id, 0.0):
                    scores[pref_id] = clamped
        return tuple(scores_by_text)
