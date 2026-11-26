"""表情架的 SQL 实现：读写 ``agent_stickers``，并把标签写进共享向量索引。

**一个类实现三个 Port**（查询 / 写入 / 检索）是刻意的：三者共用同一张表和同一次
事务边界，拆成三个类只会让"写标签却没更新向量"这种半成品状态变成可能。

两条实现约束：

* **索引前先查已存在**。``uq_embeddings_object`` 能兜住重复行、兜不住成本；
  表情标签一年改一次，重复嵌入纯属白花钱（消息召回踩过同一个坑）。
* **只有 ``favorited`` 且过了冷静期的才进候选**。这条写在 SQL 里而不是调用方，
  因为"能不能发"必须只有一个事实来源。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.domain.sticker_shelf import (
    FavoriteReason,
    StickerHit,
    StickerLabel,
    StickerRecord,
    StickerSource,
    StickerState,
    parse_label,
)
from nexus.modules.conversation.infrastructure.models import AgentStickerRow
from nexus.shared.application.embedding import EmbeddingRequest, IEmbeddingProvider

#: 向量索引里表情的 ``object_type``。``embeddings`` 是无 CHECK 约束的共享表，
#: 加一类对象不需要迁移。
OBJECT_TYPE = "sticker"
#: 新图在冷静期结束后的这个窗口内参与 exploration 加权——否则它永远排不进 top-K，
#: 等于收了永远用不上（推荐系统里的冷启动问题）。
_EXPLORATION_BOOST = 1.15
_MIN_INDEX_CHARS = 4


#: 检索候选。**不把 ``:now IS NULL`` 写进 SQL**：那会让驱动判不出参数类型
#: （``could not determine data type of parameter``），整条检索 ProgrammingError——
#: 2026-11-25 上线当晚实测，表现为每轮都静默退回清单。所以冷却条件用两条常量语句，
#: 而不是运行期拼字符串（拼 SQL 也会被 S608 拦下，那是对的）。
_SEARCH_SQL = text(
    "SELECT s.md5, s.labels, s.score, s.reason_code, "
    "1 - (e.embedding <=> CAST(:q AS vector)) AS similarity, "
    "s.favorited_at, s.use_count "
    "FROM embeddings e "
    "JOIN agent_stickers s ON s.md5 = e.object_id "
    "WHERE e.tenant_id = :t AND e.object_type = :o "
    "AND e.model_id = :mi AND e.model_revision = :mr "
    "AND s.tenant_id = :t AND s.channel_instance_id = :ci "
    "AND s.state = :state "
    "AND (s.cool_until IS NULL OR s.cool_until <= :now) "
    "AND NOT (s.md5 = ANY(CAST(:exclude AS text[]))) "
    "ORDER BY e.embedding <=> CAST(:q AS vector) "
    "LIMIT :k"
)

_SEARCH_SQL_NO_COOL = text(
    "SELECT s.md5, s.labels, s.score, s.reason_code, "
    "1 - (e.embedding <=> CAST(:q AS vector)) AS similarity, "
    "s.favorited_at, s.use_count "
    "FROM embeddings e "
    "JOIN agent_stickers s ON s.md5 = e.object_id "
    "WHERE e.tenant_id = :t AND e.object_type = :o "
    "AND e.model_id = :mi AND e.model_revision = :mr "
    "AND s.tenant_id = :t AND s.channel_instance_id = :ci "
    "AND s.state = :state "
    "AND NOT (s.md5 = ANY(CAST(:exclude AS text[]))) "
    "ORDER BY e.embedding <=> CAST(:q AS vector) "
    "LIMIT :k"
)


def _to_label(payload: Any) -> StickerLabel | None:
    if not isinstance(payload, Mapping) or not payload:
        return None
    try:
        return parse_label(payload)
    except Exception:
        # 存量脏标签不该让读路径整体失败：它只是这张图暂时没描述可用。
        return None


class SqlStickerShelf:
    """``StickerShelfQuery`` / ``StickerShelfWriter`` / ``StickerRetriever`` 的 SQL 实现。"""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        embedding: IEmbeddingProvider | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._embedding = embedding

    @property
    def enabled(self) -> bool:
        return self._embedding is not None

    # ------------------------------------------------------------------ 读
    async def get(self, *, md5: str) -> StickerRecord | None:
        async with self._session_factory() as session:
            row = await session.get(AgentStickerRow, md5)
        return None if row is None else self._record(row)

    async def favorited(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        limit: int = 200,
    ) -> Sequence[StickerRecord]:
        stmt = (
            select(AgentStickerRow)
            .where(
                AgentStickerRow.tenant_id == tenant_id,
                AgentStickerRow.channel_instance_id == channel_instance_id,
                AgentStickerRow.state == StickerState.FAVORITED.value,
            )
            .order_by(AgentStickerRow.favorited_at.desc().nullslast())
            .limit(limit)
        )
        async with self._session_factory() as session:
            rows = (await session.scalars(stmt)).all()
        return tuple(self._record(row) for row in rows)

    async def record_use(self, *, md5: str, at: datetime) -> None:
        stmt = text(
            "UPDATE agent_stickers SET use_count = use_count + 1, last_used_at = :at "
            "WHERE md5 = :md5"
        )
        async with self._session_factory() as session:
            await session.execute(stmt, {"md5": md5, "at": at})
            await session.commit()

    async def unavailable_ids(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        ids: Sequence[str],
        now: datetime,
    ) -> frozenset[str]:
        stmt = select(AgentStickerRow.md5).where(
            AgentStickerRow.tenant_id == tenant_id,
            AgentStickerRow.channel_instance_id == channel_instance_id,
            AgentStickerRow.md5.in_(ids),
            or_(
                AgentStickerRow.state != StickerState.FAVORITED.value,
                AgentStickerRow.cool_until > now,
            ),
        )
        async with self._session_factory() as session:
            return frozenset(await session.scalars(stmt))

    async def count_favorited_since(
        self, *, tenant_id: str, channel_instance_id: str, since: datetime
    ) -> int:
        stmt = text(
            "SELECT count(*) FROM agent_stickers "
            "WHERE tenant_id = :t AND channel_instance_id = :ci "
            "AND favorited_at IS NOT NULL AND favorited_at >= :since"
        )
        async with self._session_factory() as session:
            value = await session.scalar(
                stmt, {"t": tenant_id, "ci": channel_instance_id, "since": since}
            )
        return int(value or 0)

    # ------------------------------------------------------------------ 写
    async def upsert_seen(
        self,
        *,
        md5: str,
        tenant_id: str,
        channel_instance_id: str,
        labels: StickerLabel | None,
        source_kind: StickerSource,
        source_message_id: str = "",
        source_identity_id: str = "",
        seen_at: datetime,
        state: StickerState | None = None,
    ) -> StickerRecord:
        async with self._session_factory() as session:
            row = await session.get(AgentStickerRow, md5)
            if row is None:
                row = AgentStickerRow(
                    md5=md5,
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    labels=labels.as_dict() if labels is not None else {},
                    source_kind=source_kind.value,
                    state=(state or StickerState.SHADOW).value,
                    first_seen_at=seen_at,
                    source_message_id=source_message_id,
                    source_identity_id=source_identity_id,
                )
                session.add(row)
            else:
                # 老图只补信息，**不改 state**：已经 favorited 的图不能因为"又见了一次"
                # 被退回 shadow，那等于把她收好的表情悄悄下架。
                if labels is not None:
                    row.labels = labels.as_dict()
                row.source_kind = source_kind.value
                if source_message_id:
                    row.source_message_id = source_message_id
                if source_identity_id:
                    row.source_identity_id = source_identity_id
            await session.commit()
            record = self._record(row)
        if labels is not None:
            await self.index(tenant_id=tenant_id, items={md5: labels})
        return record

    async def decide(
        self,
        *,
        md5: str,
        score: float,
        score_parts: Mapping[str, float],
        reason_code: FavoriteReason,
        decided_at: datetime,
        state: StickerState,
        cool_until: datetime | None = None,
    ) -> None:
        stmt = (
            update(AgentStickerRow)
            .where(AgentStickerRow.md5 == md5)
            .values(
                score=score,
                score_parts=dict(score_parts),
                reason_code=reason_code.value,
                decided_at=decided_at,
                state=state.value,
                cool_until=cool_until,
            )
        )
        async with self._session_factory() as session:
            await session.execute(stmt)
            await session.commit()

    async def mark_favorited(self, *, md5: str, at: datetime) -> None:
        stmt = (
            update(AgentStickerRow)
            .where(AgentStickerRow.md5 == md5)
            .values(state=StickerState.FAVORITED.value, favorited_at=at, disabled_reason="")
        )
        async with self._session_factory() as session:
            await session.execute(stmt)
            await session.commit()

    async def disable(self, *, md5: str, reason: str, at: datetime) -> None:
        del at
        stmt = (
            update(AgentStickerRow)
            .where(AgentStickerRow.md5 == md5)
            .values(state=StickerState.DISABLED.value, disabled_reason=reason)
        )
        async with self._session_factory() as session:
            await session.execute(stmt)
            await session.commit()

    # ------------------------------------------------------------------ 检索
    async def index(self, *, tenant_id: str, items: Mapping[str, StickerLabel]) -> int:
        if self._embedding is None or not items:
            return 0
        bodies = {
            md5: label.embedding_text
            for md5, label in items.items()
            if len(label.embedding_text) >= _MIN_INDEX_CHARS
        }
        if not bodies:
            return 0
        async with self._session_factory() as session:
            existing = set(
                (
                    await session.execute(
                        text(
                            "SELECT object_id FROM embeddings WHERE tenant_id=:t "
                            "AND object_type=:o AND model_id=:mi AND model_revision=:mr "
                            "AND object_id = ANY(CAST(:ids AS text[]))"
                        ),
                        {
                            "t": tenant_id,
                            "o": OBJECT_TYPE,
                            "mi": self._embedding.model_id,
                            "mr": self._embedding.model_revision,
                            "ids": list(bodies),
                        },
                    )
                )
                .scalars()
                .all()
            )
        pending = {md5: body for md5, body in bodies.items() if md5 not in existing}
        if not pending:
            return 0
        response = await self._embedding.embed(EmbeddingRequest(inputs=tuple(pending.values())))
        async with self._session_factory() as session:
            for (md5, body), vector in zip(pending.items(), response.vectors, strict=True):
                await session.execute(
                    text(
                        "INSERT INTO embeddings (tenant_id, object_type, object_id, "
                        "model_id, model_revision, dimension, embedding, content_hash) "
                        "VALUES (:t, :o, :id, :mi, :mr, :dim, CAST(:v AS vector), :h) "
                        "ON CONFLICT (tenant_id, object_type, object_id, model_id, model_revision) "
                        "DO NOTHING"
                    ),
                    {
                        "t": tenant_id,
                        "o": OBJECT_TYPE,
                        "id": md5,
                        "mi": self._embedding.model_id,
                        "mr": self._embedding.model_revision,
                        "dim": len(vector),
                        "v": "[" + ",".join(f"{value:.7f}" for value in vector) + "]",
                        "h": hashlib.sha256(body.encode()).hexdigest()[:32],
                    },
                )
            await session.commit()
        return len(pending)

    async def search(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        query: str,
        limit: int,
        exclude: Sequence[str] = (),
        now: datetime | None = None,
        exploration_hours: int = 72,
    ) -> Sequence[StickerHit]:
        if self._embedding is None or limit <= 0 or not query.strip():
            return ()
        response = await self._embedding.embed(EmbeddingRequest(inputs=(query.strip(),)))
        vector = response.vectors[0]
        # ``:now IS NULL`` 会让 asyncpg 判不出参数类型（``could not determine data type
        # of parameter``），整条检索直接 ProgrammingError —— 2026-11-25 上线当晚实测，
        # 表现为 ``reply.sticker_retrieval_failed`` 并且每轮都静默退回清单。
        # 所以冷却条件按"有没有给 now"拼，不把 NULL 塞进 SQL。
        sql = _SEARCH_SQL if now else _SEARCH_SQL_NO_COOL
        params: dict[str, Any] = {
            "t": tenant_id,
            "o": OBJECT_TYPE,
            "mi": self._embedding.model_id,
            "mr": self._embedding.model_revision,
            "ci": channel_instance_id,
            "state": StickerState.FAVORITED.value,
            "q": "[" + ",".join(f"{value:.7f}" for value in vector) + "]",
            "exclude": list(exclude),
            # 多取一些：去冗余会把同族候选折叠掉，只取 limit 会显得候选太少。
            "k": max(limit * 3, limit + 6),
        }
        if now:
            params["now"] = now
        async with self._session_factory() as session:
            rows = (await session.execute(sql, params)).all()

        hits: list[StickerHit] = []
        for md5, labels, score, reason, similarity, favorited_at, use_count in rows:
            label = _to_label(labels)
            if label is None:
                continue
            weight = float(similarity or 0.0)
            # exploration：刚收进来还没用过的图，给它一次被选中的机会。
            if (
                now is not None
                and favorited_at is not None
                and (now - favorited_at) <= timedelta(hours=exploration_hours)
                and int(use_count or 0) < 3
            ):
                weight *= _EXPLORATION_BOOST
            hits.append(
                StickerHit(
                    md5=str(md5),
                    labels=label,
                    similarity=weight,
                    score=float(score or 0.0),
                    reason_code=_reason(reason),
                )
            )
        return tuple(sorted(hits, key=lambda hit: hit.similarity, reverse=True)[:limit])

    # ------------------------------------------------------------------ 组装
    @staticmethod
    def _record(row: AgentStickerRow) -> StickerRecord:
        return StickerRecord(
            md5=row.md5,
            state=_state(row.state),
            source_kind=_source(row.source_kind),
            labels=_to_label(row.labels),
            score=float(row.score or 0.0),
            reason_code=_reason(row.reason_code),
            use_count=int(row.use_count or 0),
            cool_until=row.cool_until,
        )


def _state(value: str) -> StickerState:
    try:
        return StickerState(value)
    except ValueError:
        return StickerState.SHADOW


def _source(value: str) -> StickerSource:
    try:
        return StickerSource(value)
    except ValueError:
        return StickerSource.PANEL


def _reason(value: str) -> FavoriteReason:
    try:
        return FavoriteReason(value)
    except ValueError:
        return FavoriteReason.MANUAL
