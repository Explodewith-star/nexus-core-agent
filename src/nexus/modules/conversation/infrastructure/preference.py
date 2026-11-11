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

#: 一次打分里最多携带多少个 topic。
#:
#: **这是成本上限，也是静默丢功能的危险点**：扁平化后按偏好顺序截断，
#: 排在后面的偏好会整条不参与打分。2026-11-11 加 `pets` 时实测踩到：
#: 种子 topic 总数 53 > 40，pets 只剩前 8 个 topic 生效，而日志里一声不响，
#: 现象只是“这个偏好好像不太灵”。
#:
#: 取 64 而不是 40 的理由：**topic 串是常量**，`CachingEmbeddingProvider`
#: 的 LRU 命中之后边际成本近似为零（冷启动那一次多几十条短文本，可忽略）。
#: 真正要防的是"打包一个几百条的词表进去"，所以仍保留上限 + 告警。
#:
#: `tests/unit/test_preference.py` 有一条用例钉住"种子文件的总数不能超过
#: 这个上限"。扩偏好之前先看它。
MATCHER_TOPIC_BUDGET = 64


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

    def __init__(
        self, provider: IEmbeddingProvider, *, max_topics: int = MATCHER_TOPIC_BUDGET
    ) -> None:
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
        configured = 0
        for pref_id, topics in groups.items():
            for topic in topics:
                cleaned = (topic or "").strip()
                if not cleaned:
                    continue
                configured += 1
                if len(flattened) < self._max_topics:
                    flattened.append((pref_id, cleaned))
        if configured > len(flattened):
            # **绝不静默截断**：排在后面的偏好会整条失效，症状是"这个偏好不灵"，
            # 而排查方向会跑到阈值和模型上去。
            LOGGER.warning(
                "preference.topics_truncated",
                configured=configured,
                used=len(flattened),
                max_topics=self._max_topics,
                consequence="排在后面的偏好不参与打分，等于没配",
            )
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
