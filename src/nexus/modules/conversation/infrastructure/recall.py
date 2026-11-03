"""情节记忆的向量索引与召回（P5-R2 / P5-R3）。

为什么是「消息」而不是「事实」：画像只有十几个谓词，全量塞进 Prompt 也不过
几百字，做向量检索没有意义。真正缺的是**更早说过的话**——``recent_messages``
只覆盖最近十几条，三天前提过的一件事一旦滑出窗口就永远召不回来，模型只能
要么装傻、要么编。

分层归属：``embeddings`` 的 ``object_type`` 明确列了 ``message``，
所以“谁拥有该对象、谁写它的向量”。消息属于会话模块，这里就落在会话模块的
infrastructure——不去 knowledge 里读 ``messages`` 表，那会变成跨模块数据耦合。

检索管线固定三步，顺序不能换：

1. **硬过滤**（租户 / 会话 / 模型版本）——这是权限与正确性边界；
2. **向量近邻**取一个宽松的候选集；
3. **rerank** 只重排候选项。它改善相关性，但不负责权限，也不该被用来兜底。

排序之后仍要过证据核验（P4-R3），这里不越权。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Any, cast

import structlog
from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.ports import (
    HistoryMessage,
    RecalledMessage,
)
from nexus.shared.application.embedding import (
    EmbeddingCallError,
    EmbeddingRequest,
    IEmbeddingProvider,
)
from nexus.shared.application.rerank import (
    IRerankerProvider,
    RerankDocument,
    RerankRequest,
)

LOGGER = structlog.get_logger(__name__)

OBJECT_TYPE = "message"

#: 单次嵌入的消息条数上限。批量太小浪费往返，太大则一次失败全批重来。
_EMBED_BATCH = 16

#: 低于这个长度的消息不值得索引（"嗯""哈哈""收到"）。索引它们是纯噪音，
#: 还会在近邻查询里挤掉真正有信息量的长消息。
MIN_INDEX_CHARS = 6


def _plain_text(content: Any) -> str:
    """只取文字。图片/语音的占位符不进索引——它们对语义检索没有贡献，
    却会让每条消息看起来都像相似内容。"""
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    texts: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if str(part.get("type") or "") != "text":
            continue
        value = part.get("text")
        if isinstance(value, str) and value.strip():
            texts.append(value.strip())
    return " ".join(texts)


def _vector_literal(vector: Sequence[float]) -> str:
    """pgvector 接受 ``[1,2,3]`` 这种文本输入。走文本而不是数组绑定，
    是为了不依赖驱动对 ``vector`` 类型的适配。"""
    return "[" + ",".join(f"{value:.7f}" for value in vector) + "]"


def _content_hash(text_body: str) -> str:
    return hashlib.sha256(text_body.encode("utf-8")).hexdigest()[:32]


#: 近邻查询。**不用 f-string 拼条件**：排除列表走数组绑定，
#: 否则"拼 SQL"这个形状本身就该被静态检查拦住（S608），而这里没有任何
#: 用户数据需要拼进去——排除的是我们自己查出来的消息 id。
_NEIGHBOURS_SQL = text(
    "SELECT m.message_id, m.sender_channel_user_id, m.occurred_at, "
    "m.content, e.embedding <=> CAST(:q AS vector) AS distance "
    "FROM embeddings e "
    "JOIN messages m ON m.message_id = e.object_id "
    "WHERE e.tenant_id = :t AND e.object_type = :o "
    "AND e.model_id = :mi AND e.model_revision = :mr "
    "AND m.conversation_id = :c "
    "AND NOT EXISTS (SELECT 1 FROM episode_source_blocks b WHERE b.message_id=m.message_id) "
    "AND NOT (m.message_id = ANY(CAST(:exclude AS text[]))) "
    "AND (:no_sender_filter OR m.sender_channel_user_id = ANY(CAST(:senders AS text[]))) "
    "ORDER BY e.embedding <=> CAST(:q AS vector) "
    "LIMIT :k"
)

_EXISTING_SQL = text(
    "SELECT object_id FROM embeddings "
    "WHERE tenant_id = :t AND object_type = :o AND model_id = :mi "
    "AND model_revision = :mr "
    "AND object_id = ANY(CAST(:ids AS text[]))"
)


class SqlEpisodicRecall:
    """``EpisodicRecall`` 的 SQLAlchemy + pgvector 实现。

    ``embedding`` 为 None 时整个实现退化为空操作：没有向量能力时召回返回空，
    索引什么也不做。这与 memory 的降级策略一致——增强项缺失不该让主链路失败。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        embedding: IEmbeddingProvider | None = None,
        reranker: IRerankerProvider | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._embedding = embedding
        self._reranker = reranker

    @property
    def enabled(self) -> bool:
        return self._embedding is not None

    # ------------------------------------------------------------------ 写入
    async def index(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        messages: Sequence[HistoryMessage],
    ) -> int:
        if self._embedding is None:
            return 0

        candidates = [
            (message.message_id, _plain_text(message.content))
            for message in messages
            if len(_plain_text(message.content)) >= MIN_INDEX_CHARS
        ]
        if not candidates:
            return 0

        try:
            async with self._session_factory() as session:
                # 先查已有，避免为已索引过的消息再花一次嵌入调用。
                # 唯一约束能兜住正确性，但兜不住成本。
                blocked = set(
                    (
                        await session.execute(
                            text(
                                "SELECT message_id FROM episode_source_blocks WHERE tenant_id=:t "
                                "AND message_id=ANY(CAST(:ids AS text[]))"
                            ),
                            {"t": tenant_id, "ids": [message_id for message_id, _ in candidates]},
                        )
                    )
                    .scalars()
                    .all()
                )
                existing = set(
                    (
                        await session.execute(
                            _EXISTING_SQL,
                            {
                                "t": tenant_id,
                                "o": OBJECT_TYPE,
                                "mi": self._embedding.model_id,
                                "mr": self._embedding.model_revision,
                                "ids": [message_id for message_id, _ in candidates],
                            },
                        )
                    )
                    .scalars()
                    .all()
                )
                pending = [item for item in candidates if item[0] not in existing | blocked]
                if not pending:
                    return 0

                written = 0
                for start in range(0, len(pending), _EMBED_BATCH):
                    batch = pending[start : start + _EMBED_BATCH]
                    response = await self._embedding.embed(
                        EmbeddingRequest(inputs=tuple(body for _, body in batch))
                    )
                    for (message_id, body), vector in zip(batch, response.vectors, strict=True):
                        await session.execute(
                            text(
                                "INSERT INTO embeddings (tenant_id, object_type, object_id, "
                                "model_id, model_revision, dimension, embedding, content_hash) "
                                "VALUES (:t, :o, :oid, :mi, :mr, :dim, CAST(:vec AS vector), :h) "
                                "ON CONFLICT (tenant_id, object_type, object_id, model_id, "
                                "model_revision) DO NOTHING"
                            ),
                            {
                                "t": tenant_id,
                                "o": OBJECT_TYPE,
                                "oid": message_id,
                                "mi": response.model_id,
                                "mr": response.model_revision,
                                "dim": response.dimension,
                                "vec": _vector_literal(vector),
                                "h": _content_hash(body),
                            },
                        )
                        written += 1
                await session.commit()
                return written
        except Exception as exc:
            LOGGER.warning(
                "recall.index_failed",
                conversation_id=conversation_id,
                error=str(exc),
            )
            return 0

    # ------------------------------------------------------------------ 读取
    async def recall(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        query: str,
        exclude_message_ids: Sequence[str] = (),
        limit: int = 5,
        senders: Sequence[str] | None = None,
    ) -> Sequence[RecalledMessage]:
        if self._embedding is None or limit <= 0 or not query.strip():
            return ()

        try:
            response = await self._embedding.embed(EmbeddingRequest(inputs=(query.strip(),)))
        except EmbeddingCallError as exc:
            LOGGER.warning("recall.embed_query_failed", error=str(exc))
            return ()
        if not response.vectors:
            return ()
        query_vector = _vector_literal(response.vectors[0])

        # 候选数比最终要的多一倍，给 rerank 留出重排空间；没有 rerank 时
        # 直接截到 limit。
        candidates = max(limit * 2, limit)
        params: dict[str, Any] = {
            "t": tenant_id,
            "o": OBJECT_TYPE,
            "c": conversation_id,
            "mi": response.model_id,
            "mr": response.model_revision,
            "q": query_vector,
            "k": candidates,
            "exclude": list(exclude_message_ids),
            "no_sender_filter": not senders,
            "senders": list(senders) if senders else [""],
        }

        try:
            async with self._session_factory() as session:
                rows = (await session.execute(_NEIGHBOURS_SQL, params)).all()
        except Exception as exc:
            LOGGER.warning("recall.query_failed", conversation_id=conversation_id, error=str(exc))
            return ()

        hits = [
            RecalledMessage(
                message_id=str(row[0]),
                sender_channel_user_id=str(row[1]),
                occurred_at=row[2],
                text=_plain_text(row[3]),
                score=1.0 - float(row[4]),
            )
            for row in rows
        ]
        hits = [hit for hit in hits if hit.text]
        if not hits:
            return ()
        return await self._maybe_rerank(query=query, hits=hits, limit=limit)

    async def _maybe_rerank(
        self, *, query: str, hits: list[RecalledMessage], limit: int
    ) -> Sequence[RecalledMessage]:
        """用 reranker 重排候选。

        没有 reranker 时按向量距离取前 ``limit`` 条；reranker 失败也退回同样的
        结果——重排只影响顺序，不该让整次召回失败。
        """
        if self._reranker is None:
            return hits[:limit]

        documents = tuple(RerankDocument(doc_id=hit.message_id, text=hit.text) for hit in hits)
        try:
            ranked = await self._reranker.rerank(
                RerankRequest(query=query, documents=documents, top_n=limit)
            )
        except Exception as exc:  # Port 约定不得抛异常，捕获范围故意放宽
            LOGGER.warning("recall.rerank_failed", error=str(exc))
            return hits[:limit]

        by_id = {hit.message_id: hit for hit in hits}
        ordered: list[RecalledMessage] = []
        for item in ranked:
            hit = by_id.get(item.doc_id)
            if hit is None:
                continue
            ordered.append(
                RecalledMessage(
                    message_id=hit.message_id,
                    sender_channel_user_id=hit.sender_channel_user_id,
                    occurred_at=hit.occurred_at,
                    text=hit.text,
                    score=item.score,
                )
            )
        # reranker 只返回它认为相关的若干条；截到 limit 即可。
        return ordered[:limit] or hits[:limit]

    # ------------------------------------------------------------ 遗忘清理
    async def purge_objects(
        self, *, tenant_id: str, object_type: str, object_ids: Sequence[str]
    ) -> int:
        """按对象坐标删向量。幂等——重复调用删 0 行。"""
        if not object_ids:
            return 0
        try:
            async with self._session_factory() as session:
                result = cast(
                    CursorResult[Any],
                    await session.execute(
                        text(
                            "DELETE FROM embeddings WHERE tenant_id = :t AND object_type = :o "
                            "AND object_id = ANY(CAST(:ids AS text[]))"
                        ),
                        {"t": tenant_id, "o": object_type, "ids": list(object_ids)},
                    ),
                )
                await session.commit()
        except Exception as exc:  # 遗忘流程里失败必须冒泡，见下
            LOGGER.warning("recall.purge_objects_failed", error=str(exc))
            raise
        return int(result.rowcount or 0)

    async def purge_containing_text(self, *, tenant_id: str, fragments: Sequence[str]) -> int:
        """删掉消息正文包含任一 ``fragments`` 的消息向量。

        这是遗忘里最容易漏的一步：事实删了，但当初那句话的向量还在，
        语义召回照样能把它捞回来——"以为删了其实没删"。所以这里连
        ``messages`` 表一起查（消息属于本模块，不算跨模块读取）。

        方向刻意选"宁可多删"：一句闲聊里顺带提到的内容被一起清掉，
        代价远小于隐私残留。

        **失败必须冒泡**（与召回路径相反）：召回失败只影响这一次的答案质量，
        清理失败会让"已遗忘"变成谎言。
        """
        cleaned = [item.strip() for item in fragments if item.strip()]
        if not cleaned:
            return 0
        try:
            async with self._session_factory() as session:
                result = cast(
                    CursorResult[Any],
                    await session.execute(
                        text(
                            # ``messages`` 没有 tenant_id 列——租户在 conversations 上，
                            # 所以必须经会话表收窄。少了这一步就是跨租户删除。
                            "DELETE FROM embeddings e USING messages m, conversations c "
                            "WHERE e.object_type = :o AND e.object_id = m.message_id "
                            "AND m.conversation_id = c.conversation_id "
                            "AND e.tenant_id = :t AND c.tenant_id = :t "
                            "AND EXISTS ("
                            "  SELECT 1 FROM unnest(CAST(:fragments AS text[])) AS f "
                            "  WHERE m.content::text LIKE '%' || f || '%'"
                            ")"
                        ),
                        {"t": tenant_id, "o": OBJECT_TYPE, "fragments": cleaned},
                    ),
                )
                await session.commit()
        except Exception as exc:
            LOGGER.warning("recall.purge_containing_failed", error=str(exc))
            raise
        return int(result.rowcount or 0)


__all__ = ["MIN_INDEX_CHARS", "OBJECT_TYPE", "SqlEpisodicRecall"]
