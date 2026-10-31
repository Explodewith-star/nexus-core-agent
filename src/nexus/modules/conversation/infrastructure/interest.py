"""
兴趣分（W4）：消息与「这个人关心什么」的匹配度。

**已不在回复链路里**（P2 起）：自动回复的兴趣分换成了
``EmbeddingPreferenceMatcher``——它算「这条消息和她**自己的**偏好有多像」，
而这里算的是「和**发言人的画像**有多像」。后者从设计上就不成立：群里 A 在聊
他自己喜欢的摄影，她凭什么插话？

保留它是因为 ``ConversationMemory.interest_terms`` 仍是一个合法能力
（"这个人关心什么"），只是不再用来决定要不要开口。


**为什么不用模型打分**：最直接的做法是每条群消息都问一次模型"这条和该用户
的兴趣相关吗"。三个问题：

1. 成本——群里每条消息都多一次调用，而绝大多数消息根本不会触发回复；
2. 延迟——参与决策要等模型，回复必然更慢；
3. **行为本身可疑**——"每条消息都在判断"是个很机械的模式，而它发生在风控
   最敏感的时刻（正准备说话之前）。

本地 embedding 相似度把这三件事一起解决：毫秒级、零额外调用、完全离线。

**画像为空时必须短路返回 0，不许"猜"**。没有画像时任何"我觉得他可能感兴趣"
都是编的；群里乱插话比不说话糟得多。
"""

from __future__ import annotations

import math
from collections.abc import Sequence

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


class EmbeddingInterestScorer:
    """把消息与画像词条做一次批量嵌入，取最大余弦。

    **一次请求嵌入全部输入**：消息 + N 个词条。硅基流动按 token 计费，
    分批只会多付往返；而且 ``CachingEmbeddingProvider`` 会让重复出现的
    词条（同一个人反复提到的爱好）基本不花钱。
    """

    def __init__(
        self,
        provider: IEmbeddingProvider,
        *,
        max_terms: int = 20,
    ) -> None:
        if max_terms <= 0:
            raise ValueError("max_terms 必须为正")
        self._provider = provider
        self._max_terms = max_terms

    async def score(self, *, text: str | None, terms: Sequence[str]) -> float:
        body = (text or "").strip()
        cleaned = [term.strip() for term in terms if term and term.strip()]
        if not body or not cleaned:
            # 画像为空 / 无文本：明确短路。不"猜"，也不调用供应商。
            return 0.0
        inputs = (body, *cleaned[: self._max_terms])
        try:
            response = await self._provider.embed(EmbeddingRequest(inputs=inputs))
        except Exception as exc:
            # 兴趣分是增强项：算不出来就当 0（不主动说话），而不是让整条消息失败。
            LOGGER.warning("interest.embed_failed", error=str(exc))
            return 0.0

        message_vector = response.vectors[0]
        best = max((cosine(message_vector, vector) for vector in response.vectors[1:]), default=0.0)
        # 余弦可能为负（语义相反），参与策略只接受 [0, 1]
        return max(0.0, min(1.0, best))
