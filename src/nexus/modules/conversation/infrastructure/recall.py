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
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, cast

import structlog
from sqlalchemy import case, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.contracts.canonical_response import CanonicalResponse
from nexus.modules.conversation.application.ports import (
    HistoryMessage,
    RecalledMessage,
)
from nexus.modules.conversation.infrastructure.models import (
    ConversationRow,
    EpisodeRow,
    EpisodeSourceBlockRow,
    EpisodeSourceRow,
    MessageRow,
)
from nexus.shared.application.content import semantic_text
from nexus.shared.application.embedding import (
    EmbeddingCallError,
    EmbeddingRequest,
    EmbeddingResponse,
    IEmbeddingProvider,
)
from nexus.shared.application.rerank import (
    IRerankerProvider,
    RerankDocument,
    RerankRequest,
)
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.infra.outbox import OutboxRow

LOGGER = structlog.get_logger(__name__)

OBJECT_TYPE = "message"

#: 单次嵌入的消息条数上限。批量太小浪费往返，太大则一次失败全批重来。
_EMBED_BATCH = 16

#: 低于这个长度的消息不值得索引（"嗯""哈哈""收到"）。索引它们是纯噪音，
#: 还会在近邻查询里挤掉真正有信息量的长消息。
MIN_INDEX_CHARS = 6


def _log_purge_failure(event: str, error: Exception) -> None:
    LOGGER.warning(
        event,
        error_type=type(error).__name__,
        database_code=getattr(getattr(error, "orig", None), "sqlstate", None),
    )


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
    return semantic_text(" ".join(texts))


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
    "m.content, e.embedding <=> CAST(:q AS vector) AS distance, "
    "(SELECT array_agg(source_id) FROM ("
    "SELECT d.source_message_id AS source_id FROM social_deliveries d "
    "WHERE d.conversation_id=m.conversation_id "
    "AND d.received_ids @> jsonb_build_array(m.message_id) "
    "UNION SELECT ds.message_id AS source_id FROM social_delivery_sources ds "
    "JOIN social_deliveries d ON d.response_id=ds.response_id "
    "WHERE d.conversation_id=m.conversation_id "
    "AND d.received_ids @> jsonb_build_array(m.message_id)) causal_sources) AS source_message_ids "
    "FROM embeddings e "
    "JOIN messages m ON m.message_id = e.object_id "
    "WHERE e.tenant_id = :t AND e.object_type = :o "
    "AND e.model_id = :mi AND e.model_revision = :mr "
    "AND m.conversation_id = :c "
    "AND NOT m.memory_learning_blocked "
    "AND NOT EXISTS (SELECT 1 FROM episode_source_blocks b WHERE b.message_id=m.message_id) "
    "AND NOT EXISTS (SELECT 1 FROM social_deliveries d "
    "WHERE d.tenant_id=:t AND d.conversation_id=m.conversation_id "
    "AND d.received_ids @> jsonb_build_array(m.message_id) "
    "AND (EXISTS (SELECT 1 FROM episode_source_blocks b "
    "WHERE b.message_id=d.source_message_id) OR EXISTS ("
    "SELECT 1 FROM social_delivery_sources ds "
    "JOIN episode_source_blocks b ON b.message_id=ds.message_id "
    "WHERE ds.response_id=d.response_id))) "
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

#: 跨会话近邻查询（C3）。从当前私聊绑定渠道坐标，再对同一实例中本人的原话排序。
#:
#: 为什么必须收窄到"他自己"：把 A 群别人说的话搬进私聊，等于让第三方的话
#: 进入证据池——模型会把别人的处境安到他头上，核验还会误判通过（R2）。
#: 为什么只在私聊用：群里每多一句别处的内容就是把第三方摊开给一屋子人（R1）。
_CROSS_NEIGHBOURS_SQL = text(
    "SELECT m.message_id, m.sender_channel_user_id, m.occurred_at, "
    "m.content, e.embedding <=> CAST(:q AS vector) AS distance, "
    "c.display_name, c.title "
    "FROM embeddings e "
    "JOIN messages m ON m.message_id = e.object_id "
    "JOIN conversations c ON c.conversation_id = m.conversation_id "
    "JOIN conversations origin ON origin.conversation_id = :c "
    "WHERE e.tenant_id = :t AND e.object_type = :o "
    "AND e.model_id = :mi AND e.model_revision = :mr "
    "AND c.tenant_id = :t AND origin.tenant_id = :t AND origin.kind = 'direct' "
    "AND c.channel_type = origin.channel_type "
    "AND c.channel_instance_id = origin.channel_instance_id "
    "AND m.conversation_id <> :c "
    "AND NOT m.memory_learning_blocked "
    "AND m.sender_channel_user_id = :sender "
    "AND NOT EXISTS (SELECT 1 FROM episode_source_blocks b WHERE b.message_id=m.message_id) "
    "AND NOT (m.message_id = ANY(CAST(:exclude AS text[]))) "
    "ORDER BY e.embedding <=> CAST(:q AS vector) "
    "LIMIT :k"
)

_FORGET_MESSAGES_SQL = text(
    "SELECT m.conversation_id, m.message_id FROM messages m "
    "JOIN conversations c ON c.conversation_id=m.conversation_id "
    "WHERE c.tenant_id=:t AND (:all_conversations OR "
    "m.conversation_id=ANY(CAST(:conversations AS text[]))) "
    "AND (:unscoped OR (c.channel_type=:channel_type AND c.channel_instance_id=:instance_id "
    "AND (m.sender_channel_user_id=:sender OR "
    "(c.kind='direct' AND m.sender_channel_user_id=:agent AND EXISTS ("
    "SELECT 1 FROM messages own WHERE own.conversation_id=m.conversation_id "
    "AND own.sender_channel_user_id=:sender))))) "
    "AND EXISTS ("
    "SELECT 1 FROM unnest(CAST(:fragments AS text[])) AS f "
    "WHERE strpos(m.content::text, f) > 0) "
    "ORDER BY m.conversation_id, m.message_id"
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
        identity_lookup: Callable[[str, str], Awaitable[tuple[str, str, str] | None]] | None = None,
        agent_channel_user_id: str | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._embedding = embedding
        self._reranker = reranker
        self._identity_lookup = identity_lookup
        self._agent = agent_channel_user_id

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
        raise_on_failure: bool = False,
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
                                "AND message_id=ANY(CAST(:ids AS text[])) "
                                "UNION SELECT message_id FROM messages "
                                "WHERE conversation_id=:c AND memory_learning_blocked "
                                "AND message_id=ANY(CAST(:ids AS text[]))"
                            ),
                            {
                                "t": tenant_id,
                                "c": conversation_id,
                                "ids": [message_id for message_id, _ in candidates],
                            },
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

                await session.commit()
                embedded: list[tuple[str, str, tuple[float, ...], EmbeddingResponse]] = []
                for start in range(0, len(pending), _EMBED_BATCH):
                    batch = pending[start : start + _EMBED_BATCH]
                    response = await self._embedding.embed(
                        EmbeddingRequest(inputs=tuple(body for _, body in batch))
                    )
                    for (message_id, body), vector in zip(batch, response.vectors, strict=True):
                        embedded.append((message_id, body, vector, response))

                conversation = await session.scalar(
                    select(ConversationRow.conversation_id)
                    .where(
                        ConversationRow.conversation_id == conversation_id,
                        ConversationRow.tenant_id == tenant_id,
                    )
                    .with_for_update()
                )
                if conversation is None:
                    raise InvalidValueError("Message index conversation is outside tenant scope")
                pending_ids = [message_id for message_id, _ in pending]
                found = set(
                    (
                        await session.scalars(
                            select(MessageRow.message_id).where(
                                MessageRow.conversation_id == conversation_id,
                                MessageRow.message_id.in_(pending_ids),
                            )
                        )
                    ).all()
                )
                if found != set(pending_ids):
                    raise InvalidValueError("Message index source is outside conversation scope")
                blocked = set(
                    (
                        await session.scalars(
                            select(EpisodeSourceBlockRow.message_id).where(
                                EpisodeSourceBlockRow.tenant_id == tenant_id,
                                EpisodeSourceBlockRow.message_id.in_(pending_ids),
                            )
                        )
                    ).all()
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
                                "ids": pending_ids,
                            },
                        )
                    )
                    .scalars()
                    .all()
                )
                written = 0
                for message_id, body, vector, response in embedded:
                    if message_id in existing | blocked:
                        continue
                    inserted = await session.scalar(
                        text(
                            "INSERT INTO embeddings (tenant_id, object_type, object_id, "
                            "model_id, model_revision, dimension, embedding, content_hash) "
                            "VALUES (:t, :o, :oid, :mi, :mr, :dim, CAST(:vec AS vector), :h) "
                            "ON CONFLICT (tenant_id, object_type, object_id, model_id, "
                            "model_revision) DO NOTHING RETURNING object_id"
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
                    if inserted is not None:
                        written += 1
                await session.commit()
                return written
        except Exception as exc:
            LOGGER.warning(
                "recall.index_failed",
                conversation_id=conversation_id,
                error=str(exc),
            )
            if raise_on_failure:
                raise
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
                source_message_ids=tuple(row[5] or ()),
            )
            for row in rows
        ]
        hits = [hit for hit in hits if hit.text]
        if not hits:
            return ()
        return await self._maybe_rerank(query=query, hits=hits, limit=limit)

    async def recall_across(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        query: str,
        sender: str,
        exclude_message_ids: Sequence[str] = (),
        limit: int = 5,
    ) -> Sequence[RecalledMessage]:
        """在**别的会话**里找这个人自己说过的话（C3）。

        只由私聊触发、只收窄到 ``sender`` 本人，理由见 ``_CROSS_NEIGHBOURS_SQL``。
        结果带 ``conversation_name``（会话显示名），渲染时要说清"这话是在哪儿说的"。
        """
        if self._embedding is None or limit <= 0 or not query.strip() or not sender:
            return ()
        try:
            response = await self._embedding.embed(EmbeddingRequest(inputs=(query.strip(),)))
        except EmbeddingCallError as exc:
            LOGGER.warning("recall.cross_embed_query_failed", error=str(exc))
            return ()
        if not response.vectors:
            return ()
        try:
            async with self._session_factory() as session:
                rows = (
                    await session.execute(
                        _CROSS_NEIGHBOURS_SQL,
                        {
                            "t": tenant_id,
                            "o": OBJECT_TYPE,
                            "c": conversation_id,
                            "sender": sender,
                            "mi": response.model_id,
                            "mr": response.model_revision,
                            "q": _vector_literal(response.vectors[0]),
                            "k": max(limit * 2, limit),
                            "exclude": list(exclude_message_ids),
                        },
                    )
                ).all()
        except Exception as exc:
            LOGGER.warning("recall.cross_query_failed", error=str(exc))
            return ()
        hits = [
            RecalledMessage(
                message_id=str(row[0]),
                sender_channel_user_id=str(row[1]),
                occurred_at=row[2],
                text=_plain_text(row[3]),
                score=1.0 - float(row[4]),
                conversation_name=str(row[5] or row[6] or ""),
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
        for item in ranked.hits:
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
                    source_message_ids=hit.source_message_ids,
                )
            )
        # reranker 只返回它认为相关的若干条；截到 limit 即可。
        return ordered[:limit] or hits[:limit]

    # ------------------------------------------------------------ 遗忘清理
    @staticmethod
    async def fence_memory_sources(
        session: AsyncSession,
        tenant_id: str,
        source_message_ids: Sequence[str],
        reason_code: str,
    ) -> None:
        """Block known sources in the caller's transaction, without deleting their vectors."""
        if reason_code not in {"corrected", "forgotten"}:
            raise ValueError("Unsupported memory source fence reason")
        # The authoritative reason remains in memory_source_invalidations. This
        # table only needs its existing non-private suppression category.
        block_reason = "forgotten" if reason_code == "forgotten" else "expired"
        ids = sorted(set(source_message_ids))
        if not ids:
            return
        rows = (
            await session.execute(
                select(MessageRow.message_id, MessageRow.conversation_id)
                .join(
                    ConversationRow, ConversationRow.conversation_id == MessageRow.conversation_id
                )
                .where(ConversationRow.tenant_id == tenant_id, MessageRow.message_id.in_(ids))
            )
        ).all()
        if {row.message_id for row in rows} != set(ids):
            raise ValueError("Cannot fence a missing or out-of-tenant message source")
        conversations = sorted({row.conversation_id for row in rows})
        await session.execute(
            select(ConversationRow.conversation_id)
            .where(
                ConversationRow.tenant_id == tenant_id,
                ConversationRow.conversation_id.in_(conversations),
            )
            .order_by(ConversationRow.conversation_id)
            .with_for_update()
        )
        locked_sources = set(
            (
                await session.scalars(
                    select(MessageRow.message_id)
                    .join(
                        ConversationRow,
                        ConversationRow.conversation_id == MessageRow.conversation_id,
                    )
                    .where(ConversationRow.tenant_id == tenant_id, MessageRow.message_id.in_(ids))
                    .order_by(MessageRow.message_id)
                    .with_for_update(of=MessageRow)
                )
            ).all()
        )
        if locked_sources != set(ids):
            raise ValueError("Message sources changed while establishing the forget fence")
        blocked_sources = set(
            (
                await session.scalars(
                    insert(EpisodeSourceBlockRow)
                    .values(
                        [
                            {
                                "message_id": message_id,
                                "tenant_id": tenant_id,
                                "reason_code": block_reason,
                            }
                            for message_id in ids
                        ]
                    )
                    .on_conflict_do_update(
                        index_elements=["message_id"],
                        set_={
                            "reason_code": case(
                                (EpisodeSourceBlockRow.reason_code == "forgotten", "forgotten"),
                                else_=block_reason,
                            )
                        },
                        where=EpisodeSourceBlockRow.tenant_id == tenant_id,
                    )
                    .returning(EpisodeSourceBlockRow.message_id)
                )
            ).all()
        )
        if blocked_sources != set(ids):
            raise ValueError("Message source block belongs to another tenant")
        await SqlEpisodicRecall._cancel_unpublished_source_replies(
            session,
            conversation_ids=conversations,
            source_message_ids=ids,
            reason_code=reason_code,
        )

    @staticmethod
    async def fence_forgotten_sources(
        session: AsyncSession, tenant_id: str, source_message_ids: Sequence[str]
    ) -> None:
        await SqlEpisodicRecall.fence_memory_sources(
            session, tenant_id, source_message_ids, "forgotten"
        )

    @staticmethod
    async def _cancel_unpublished_source_replies(
        session: AsyncSession,
        *,
        conversation_ids: Sequence[str],
        source_message_ids: Sequence[str],
        reason_code: str,
    ) -> None:
        rows = (
            await session.scalars(
                select(OutboxRow)
                .where(
                    OutboxRow.aggregate_type == "conversation",
                    OutboxRow.aggregate_id.in_(conversation_ids),
                    OutboxRow.event_type == "response.ready",
                    OutboxRow.published_at.is_(None),
                    OutboxRow.payload["conversation_id"].astext.in_(conversation_ids),
                    OutboxRow.payload["reply_to"]["message_id"].astext.in_(source_message_ids),
                )
                .order_by(OutboxRow.id)
                .with_for_update()
            )
        ).all()
        for row in rows:
            payload = dict(row.payload)
            if payload.get("action") != "reply":
                continue
            payload["action"] = "no_reply"
            payload["claims"] = []
            payload["ext"] = {"cancellation_reason": f"memory_source_{reason_code}"}
            for key in ("content_parts", "delivery", "render", "reaction", "target_message_id"):
                payload.pop(key, None)
            row.payload = CanonicalResponse.model_validate(payload).model_dump(
                mode="json", exclude_none=True
            )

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
            _log_purge_failure("recall.purge_objects_failed", exc)
            raise
        return int(result.rowcount or 0)

    async def purge_sources(self, *, tenant_id: str, source_message_ids: Sequence[str]) -> int:
        """按持久来源坐标封存并清理，不依赖仍然保有被遗忘的值。"""
        ids = sorted(set(source_message_ids))
        if not ids:
            return 0
        try:
            async with self._session_factory() as session:
                conversations = list(
                    (
                        await session.scalars(
                            select(ConversationRow.conversation_id)
                            .join(
                                MessageRow,
                                MessageRow.conversation_id == ConversationRow.conversation_id,
                            )
                            .where(
                                ConversationRow.tenant_id == tenant_id,
                                MessageRow.message_id.in_(ids),
                            )
                            .distinct()
                            .order_by(ConversationRow.conversation_id)
                        )
                    ).all()
                )
                if conversations:
                    await session.execute(
                        select(ConversationRow.conversation_id)
                        .where(
                            ConversationRow.tenant_id == tenant_id,
                            ConversationRow.conversation_id.in_(conversations),
                        )
                        .order_by(ConversationRow.conversation_id)
                        .with_for_update()
                    )
                sources = list(
                    (
                        await session.scalars(
                            select(MessageRow.message_id)
                            .join(
                                ConversationRow,
                                ConversationRow.conversation_id == MessageRow.conversation_id,
                            )
                            .where(
                                ConversationRow.tenant_id == tenant_id,
                                MessageRow.message_id.in_(ids),
                            )
                            .order_by(MessageRow.message_id)
                        )
                    ).all()
                )
                deleted = await self._purge_source_rows(
                    session, tenant_id=tenant_id, sources=sources
                )
                orphaned = sorted(set(ids) - set(sources))
                if orphaned:
                    result = cast(
                        CursorResult[Any],
                        await session.execute(
                            text(
                                "DELETE FROM embeddings WHERE tenant_id=:t "
                                "AND object_type='message' "
                                "AND object_id=ANY(CAST(:ids AS text[]))"
                            ),
                            {"t": tenant_id, "ids": orphaned},
                        ),
                    )
                    deleted += int(result.rowcount or 0)
                await session.commit()
        except Exception as exc:
            _log_purge_failure("recall.purge_sources_failed", exc)
            raise
        return deleted

    async def purge_containing_text(
        self,
        *,
        tenant_id: str,
        fragments: Sequence[str],
        subject_identity_id: str | None = None,
    ) -> int:
        """封存包含 ``fragments`` 的消息来源并删除相关消息和情节向量。

        这是遗忘里最容易漏的一步：事实删了，但当初那句话的向量还在，
        语义召回照样能把它捞回来——"以为删了其实没删"。所以这里连
        ``messages`` 表一起查（消息属于本模块，不算跨模块读取）。

        传入主体时，只清该渠道身份的消息和其私聊中的 Agent 复述。
        不传主体时保留底层显式调用的租户范围语义。

        **失败必须冒泡**（与召回路径相反）：召回失败只影响这一次的答案质量，
        清理失败会让"已遗忘"变成谎言。
        """
        cleaned = [item.strip() for item in fragments if item.strip()]
        if not cleaned:
            return 0
        try:
            scope: dict[str, object] = {
                "unscoped": subject_identity_id is None,
                "channel_type": "",
                "instance_id": "",
                "sender": "",
                "agent": "",
            }
            if subject_identity_id is not None:
                if self._identity_lookup is None or not self._agent:
                    raise RuntimeError("缺少主体或 Agent 身份，无法安全限定遗忘范围")
                identity = await self._identity_lookup(tenant_id, subject_identity_id)
                if identity is None:
                    raise RuntimeError("找不到遗忘主体的渠道身份")
                scope.update(
                    channel_type=identity[0],
                    instance_id=identity[1],
                    sender=identity[2],
                    agent=self._agent,
                )
            async with self._session_factory() as session:
                initial = (
                    await session.execute(
                        _FORGET_MESSAGES_SQL,
                        {
                            "t": tenant_id,
                            "fragments": cleaned,
                            "conversations": [],
                            "all_conversations": True,
                            **scope,
                        },
                    )
                ).all()
                conversations = sorted({row.conversation_id for row in initial})
                if not conversations:
                    return 0
                await session.execute(
                    select(ConversationRow.conversation_id)
                    .where(
                        ConversationRow.tenant_id == tenant_id,
                        ConversationRow.conversation_id.in_(conversations),
                    )
                    .order_by(ConversationRow.conversation_id)
                    .with_for_update()
                )
                sources = [
                    row.message_id
                    for row in (
                        await session.execute(
                            _FORGET_MESSAGES_SQL,
                            {
                                "t": tenant_id,
                                "fragments": cleaned,
                                "conversations": conversations,
                                "all_conversations": False,
                                **scope,
                            },
                        )
                    ).all()
                ]
                if not sources:
                    return 0
                deleted = await self._purge_source_rows(
                    session, tenant_id=tenant_id, sources=sources
                )
                await session.commit()
        except Exception as exc:
            _log_purge_failure("recall.purge_containing_failed", exc)
            raise
        return deleted

    @staticmethod
    async def _purge_source_rows(
        session: AsyncSession, *, tenant_id: str, sources: Sequence[str]
    ) -> int:
        if not sources:
            return 0
        episode_ids = list(
            (
                await session.scalars(
                    select(EpisodeRow.episode_id)
                    .where(
                        EpisodeRow.tenant_id == tenant_id,
                        or_(
                            EpisodeRow.source_message_id.in_(sources),
                            EpisodeRow.context_message_id.in_(sources),
                            select(EpisodeSourceRow.message_id)
                            .where(
                                EpisodeSourceRow.episode_id == EpisodeRow.episode_id,
                                EpisodeSourceRow.message_id.in_(sources),
                            )
                            .exists(),
                        ),
                    )
                    .order_by(EpisodeRow.episode_id)
                    .with_for_update()
                )
            ).all()
        )
        await session.execute(
            insert(EpisodeSourceBlockRow)
            .values(
                [
                    {
                        "message_id": message_id,
                        "tenant_id": tenant_id,
                        "reason_code": "forgotten",
                    }
                    for message_id in sources
                ]
            )
            .on_conflict_do_update(
                index_elements=["message_id"],
                set_={"tenant_id": tenant_id, "reason_code": "forgotten"},
            )
        )
        result = cast(
            CursorResult[Any],
            await session.execute(
                text(
                    "DELETE FROM embeddings WHERE tenant_id=:t AND "
                    "((object_type='message' AND object_id=ANY(CAST(:sources AS text[]))) "
                    "OR (object_type='episode' AND "
                    "object_id=ANY(CAST(:episodes AS text[]))))"
                ),
                {"t": tenant_id, "sources": list(sources), "episodes": episode_ids},
            ),
        )
        return int(result.rowcount or 0)


__all__ = ["MIN_INDEX_CHARS", "OBJECT_TYPE", "SqlEpisodicRecall"]
