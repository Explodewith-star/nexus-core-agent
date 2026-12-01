"""Persistent event sources, scoped hybrid retrieval and transactional deletion."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, cast

import structlog
from sqlalchemy import delete, exists, func, or_, select, text, true, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from nexus.modules.conversation.application.episode_memory import _text
from nexus.modules.conversation.application.ports import HistoryMessage, PendingMessage
from nexus.modules.conversation.domain.episode import Episode, EpisodeCategory, EpisodeVisibility
from nexus.modules.conversation.domain.value_objects import ConversationKind
from nexus.modules.conversation.infrastructure.models import (
    ConversationRow,
    EpisodePrivacyRow,
    EpisodeRow,
    EpisodeSourceBlockRow,
    EpisodeSourceRow,
    EpisodeUsageRow,
    MessageRow,
)
from nexus.shared.application.embedding import EmbeddingRequest, IEmbeddingProvider
from nexus.shared.application.llm import LlmResponse
from nexus.shared.application.pricing import pricing_for
from nexus.shared.domain.errors import InvalidValueError

LOGGER = structlog.get_logger(__name__)


async def _lock_subject(session: AsyncSession, *, tenant_id: str, subject_identity_id: str) -> None:
    key = f"{len(tenant_id)}:{tenant_id}{subject_identity_id}"
    await session.execute(
        select(
            func.pg_advisory_xact_lock(func.hashtext("nexus.episode.subject"), func.hashtext(key))
        )
    )


def episode_sources_available() -> ColumnElement[bool]:
    contributing_source = (
        select(EpisodeSourceRow.message_id)
        .where(
            EpisodeSourceRow.episode_id == EpisodeRow.episode_id,
            EpisodeSourceRow.message_id == EpisodeSourceBlockRow.message_id,
        )
        .correlate(EpisodeRow, EpisodeSourceBlockRow)
        .exists()
    )
    return ~(
        select(EpisodeSourceBlockRow.message_id)
        .where(
            EpisodeSourceBlockRow.tenant_id == EpisodeRow.tenant_id,
            EpisodeSourceBlockRow.reason_code != "private",
            or_(
                EpisodeSourceBlockRow.message_id == EpisodeRow.source_message_id,
                EpisodeSourceBlockRow.message_id == EpisodeRow.context_message_id,
                contributing_source,
            ),
        )
        .correlate(EpisodeRow)
        .exists()
    )


def _episode(row: EpisodeRow) -> Episode:
    return Episode(
        episode_id=row.episode_id,
        tenant_id=row.tenant_id,
        channel_type=row.channel_type,
        channel_instance_id=row.channel_instance_id,
        subject_identity_id=row.subject_identity_id,
        subject_channel_user_id=row.subject_channel_user_id,
        conversation_id=row.conversation_id,
        source_message_id=row.source_message_id,
        context_message_id=row.context_message_id,
        category=EpisodeCategory(row.category),
        quote=row.quote,
        context_quote=row.context_quote,
        event_date=row.event_date,
        occurred_at=row.occurred_at,
        last_confirmed_at=row.last_confirmed_at,
        confirmations=row.confirmations,
        visibility=EpisodeVisibility(row.visibility),
    )


class SqlEpisodeStore:
    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        *,
        embedding: IEmbeddingProvider | None = None,
        agent_channel_user_id: str | None = None,
    ) -> None:
        self._factory = factory
        self._embedding = embedding
        self._agent = agent_channel_user_id

    async def record_usage(
        self, item: PendingMessage, response: LlmResponse, *, now: datetime
    ) -> None:
        async with self._factory() as session:
            session.add(
                EpisodeUsageRow(
                    tenant_id=item.tenant_id,
                    message_id=item.message_id,
                    model=response.model,
                    input_tokens=response.usage.input_tokens,
                    cached_tokens=response.usage.cached_tokens,
                    output_tokens=response.usage.output_tokens,
                    cost_micro_usd=pricing_for(response.model, now).cost_micro_usd(response.usage),
                    occurred_at=now,
                )
            )
            await session.commit()

    async def save(self, episode: Episode, *, now: datetime) -> None:
        async with self._factory() as session:
            await _lock_subject(
                session,
                tenant_id=episode.tenant_id,
                subject_identity_id=episode.subject_identity_id,
            )
            # Serialize per conversation with privacy changes; never race a secret declaration.
            conversation = await session.scalar(
                select(ConversationRow)
                .where(
                    ConversationRow.conversation_id == episode.conversation_id,
                    ConversationRow.tenant_id == episode.tenant_id,
                    ConversationRow.channel_type == episode.channel_type,
                    ConversationRow.channel_instance_id == episode.channel_instance_id,
                )
                .with_for_update()
            )
            source = await session.get(MessageRow, episode.source_message_id)
            if (
                conversation is None
                or source is None
                or source.conversation_id != episode.conversation_id
                or source.sender_channel_user_id != episode.subject_channel_user_id
                or source.occurred_at != episode.occurred_at
                or episode.occurred_at > now
                or episode.quote
                != _text(
                    HistoryMessage(
                        message_id=source.message_id,
                        sender_channel_user_id=source.sender_channel_user_id,
                        occurred_at=source.occurred_at,
                        content=source.content,
                    )
                )
            ):
                raise InvalidValueError("Episode source does not belong to its subject or scope")
            block = await session.get(EpisodeSourceBlockRow, source.message_id)
            if block is not None and block.reason_code != "private":
                LOGGER.warning("episode.source_blocked", message_id=source.message_id)
                return
            if await session.get(EpisodeSourceRow, source.message_id):
                return
            if episode.context_message_id:
                context = await session.get(MessageRow, episode.context_message_id)
                if (
                    context is None
                    or self._agent is None
                    or context.sender_channel_user_id != self._agent
                    or context.conversation_id != episode.conversation_id
                    or (context.occurred_at, context.channel_sequence or -1, context.message_id)
                    >= (source.occurred_at, source.channel_sequence or -1, source.message_id)
                    or episode.context_quote
                    != _text(
                        HistoryMessage(
                            message_id=context.message_id,
                            sender_channel_user_id=context.sender_channel_user_id,
                            occurred_at=context.occurred_at,
                            content=context.content,
                        )
                    )
                ):
                    raise InvalidValueError("Episode answer context is not earlier source evidence")
                context_block = await session.get(EpisodeSourceBlockRow, context.message_id)
                if context_block is not None and context_block.reason_code != "private":
                    LOGGER.warning("episode.context_blocked", message_id=context.message_id)
                    return
            private = episode.visibility is EpisodeVisibility.PRIVATE or await session.scalar(
                select(
                    exists().where(
                        EpisodePrivacyRow.conversation_id == episode.conversation_id,
                        EpisodePrivacyRow.subject_channel_user_id
                        == episode.subject_channel_user_id,
                        EpisodePrivacyRow.tenant_id == episode.tenant_id,
                    )
                )
            )
            statement = insert(EpisodeRow).values(
                episode_id=episode.episode_id,
                tenant_id=episode.tenant_id,
                channel_type=episode.channel_type,
                channel_instance_id=episode.channel_instance_id,
                subject_identity_id=episode.subject_identity_id,
                subject_channel_user_id=episode.subject_channel_user_id,
                conversation_id=episode.conversation_id,
                source_message_id=episode.source_message_id,
                context_message_id=episode.context_message_id,
                category=episode.category.value,
                quote=episode.quote,
                context_quote=episode.context_quote,
                event_date=episode.event_date,
                occurred_at=episode.occurred_at,
                last_confirmed_at=episode.last_confirmed_at,
                confirmations=1,
                visibility="private" if private else "public",
                expires_at=episode.last_confirmed_at + timedelta(days=episode.lifetime_days),
            )
            await session.execute(statement.on_conflict_do_nothing(index_elements=["episode_id"]))
            row = await session.scalar(
                select(EpisodeRow)
                .where(EpisodeRow.episode_id == episode.episode_id)
                .with_for_update()
            )
            if row is None:
                raise InvalidValueError("Episode insertion did not persist")
            existing_source = await session.scalar(
                select(exists().where(EpisodeSourceRow.episode_id == episode.episode_id))
            )
            if existing_source and source.occurred_at > row.last_confirmed_at:
                row.confirmations = min(row.confirmations + 1, 8)
                row.last_confirmed_at = source.occurred_at
                row.expires_at = source.occurred_at + timedelta(days=episode.lifetime_days)
            if private:
                row.visibility = "private"
                await self._block(
                    session, [source.message_id], tenant=episode.tenant_id, reason="private"
                )
            session.add(EpisodeSourceRow(message_id=source.message_id, episode_id=row.episode_id))
            await session.commit()
        await self._index(episode)

    async def _index(self, episode: Episode) -> None:
        if self._embedding is None:
            return
        try:
            async with self._factory() as session:
                parameters: dict[str, object] = {
                    "t": episode.tenant_id,
                    "id": episode.episode_id,
                    "model": self._embedding.model_id,
                    "revision": self._embedding.model_revision,
                }
                if await session.scalar(
                    text(
                        "SELECT 1 FROM embeddings WHERE tenant_id=:t AND object_type='episode' "
                        "AND object_id=:id AND model_id=:model AND model_revision=:revision"
                    ),
                    parameters,
                ):
                    return
                response = await self._embedding.embed(EmbeddingRequest(inputs=(episode.text,)))
                parameters.update(
                    dimension=response.dimension,
                    vector="[" + ",".join(str(value) for value in response.vectors[0]) + "]",
                    hash=hashlib.sha256(episode.text.encode()).hexdigest()[:32],
                )
                conversation = await session.scalar(
                    select(ConversationRow.conversation_id)
                    .where(
                        ConversationRow.conversation_id == episode.conversation_id,
                        ConversationRow.tenant_id == episode.tenant_id,
                    )
                    .with_for_update()
                )
                if conversation is None:
                    raise InvalidValueError("Episode index conversation is outside tenant scope")
                if (
                    await session.scalar(
                        select(EpisodeRow.episode_id)
                        .where(
                            EpisodeRow.episode_id == episode.episode_id,
                            EpisodeRow.tenant_id == episode.tenant_id,
                            episode_sources_available(),
                        )
                        .with_for_update()
                    )
                    is None
                ):
                    return
                await session.execute(
                    text(
                        "INSERT INTO embeddings (tenant_id, object_type, object_id, model_id, "
                        "model_revision, dimension, embedding, content_hash) "
                        "VALUES (:t, 'episode', :id, :model, :revision, :dimension, "
                        "CAST(:vector AS vector), :hash) "
                        "ON CONFLICT DO NOTHING"
                    ),
                    parameters,
                )
                await session.commit()
        except Exception as exc:
            LOGGER.warning(
                "episode.embedding_failed", episode_id=episode.episode_id, error=str(exc)
            )

    @staticmethod
    def _owned_scope(item: PendingMessage) -> tuple[ColumnElement[bool], ...]:
        return (
            EpisodeRow.tenant_id == item.tenant_id,
            EpisodeRow.channel_type == item.channel_type,
            EpisodeRow.channel_instance_id == item.channel_instance_id,
            EpisodeRow.conversation_id == item.conversation_id,
            EpisodeRow.subject_channel_user_id == item.sender_channel_user_id,
        )

    async def owned_page(self, item: PendingMessage, *, offset: int, limit: int) -> tuple[str, ...]:
        stmt = (
            select(EpisodeRow)
            .where(
                *self._owned_scope(item),
                EpisodeRow.expires_at > item.occurred_at,
                episode_sources_available(),
            )
            .order_by(EpisodeRow.last_confirmed_at.desc(), EpisodeRow.episode_id)
            .offset(offset)
            .limit(limit)
        )
        async with self._factory() as session:
            rows = (await session.scalars(stmt)).all()
        return tuple(
            f"{row.quote[:32]} · {row.last_confirmed_at.date()} · {row.episode_id}" for row in rows
        )

    async def withdraw_owned(self, item: PendingMessage, *, episode_id: str) -> bool:
        async with self._factory.begin() as session:
            scope = (*self._owned_scope(item), EpisodeRow.episode_id == episode_id)
            identity = await session.scalar(select(EpisodeRow.subject_identity_id).where(*scope))
            if identity is None:
                return False
            await _lock_subject(session, tenant_id=item.tenant_id, subject_identity_id=identity)
            row = await session.scalar(select(EpisodeRow).where(*scope).with_for_update())
            if row is None:
                return False
            refs = set(
                await session.scalars(
                    select(EpisodeSourceRow.message_id).where(
                        EpisodeSourceRow.episode_id == episode_id
                    )
                )
            )
            refs.update(
                source for source in (row.source_message_id, row.context_message_id) if source
            )
            await self._block(
                session, sorted(refs), tenant=item.tenant_id, reason="record_withdrawn"
            )
            await session.execute(
                text(
                    "DELETE FROM embeddings WHERE tenant_id=:tenant "
                    "AND object_type='episode' AND object_id=:episode"
                ),
                {"tenant": item.tenant_id, "episode": episode_id},
            )
            await session.delete(row)
            return True

    async def candidates(
        self,
        *,
        item: PendingMessage,
        subjects: Sequence[str],
        query: str,
        limit: int,
        current_conversation_only: bool = False,
    ) -> Sequence[tuple[Episode, float]]:
        scope: tuple[ColumnElement[bool], ...] = (
            EpisodeRow.tenant_id == item.tenant_id,
            EpisodeRow.channel_type == item.channel_type,
            EpisodeRow.channel_instance_id == item.channel_instance_id,
            EpisodeRow.subject_channel_user_id.in_(subjects),
            select(MessageRow.message_id)
            .where(
                MessageRow.message_id == EpisodeRow.source_message_id,
                tuple_(
                    MessageRow.occurred_at,
                    func.coalesce(MessageRow.channel_sequence, -1),
                    MessageRow.message_id,
                )
                < tuple_(
                    item.occurred_at,
                    item.channel_sequence if item.channel_sequence is not None else -1,
                    item.message_id,
                ),
            )
            .exists(),
            EpisodeRow.expires_at > item.occurred_at,
            episode_sources_available(),
            or_(
                EpisodeRow.visibility == "public",
                (EpisodeRow.subject_channel_user_id == item.sender_channel_user_id)
                & (item.conversation_kind is ConversationKind.DIRECT),
            ),
        )
        if current_conversation_only:
            scope += (EpisodeRow.conversation_id == item.conversation_id,)
        async with self._factory() as session:
            # Lexical candidates and a recent safety net work without an embedding service.
            grams = {
                query[index : index + 2]
                for index in range(len(query) - 1)
                if query[index : index + 2].strip()
            }
            terms = [
                EpisodeRow.quote.contains(gram, autoescape=True)
                | EpisodeRow.context_quote.contains(gram, autoescape=True)
                for gram in sorted(grams)[:40]
            ]
            category = (
                "meal" if any(word in query for word in ("吃", "饭", "餐", "喝")) else "leisure"
            )
            lexical = (
                await session.scalars(
                    select(EpisodeRow)
                    .where(*scope, or_(*terms, EpisodeRow.category == category))
                    .order_by(EpisodeRow.last_confirmed_at.desc())
                    .limit(limit // 2)
                )
            ).all()
            recent = (
                await session.scalars(
                    select(EpisodeRow)
                    .where(*scope)
                    .order_by(EpisodeRow.last_confirmed_at.desc())
                    .limit(limit // 2)
                )
            ).all()
            found = {row.episode_id: (_episode(row), 0.0) for row in (*lexical, *recent)}
            if self._embedding is not None:
                try:
                    response = await self._embedding.embed(EmbeddingRequest(inputs=(query,)))
                    vector = "[" + ",".join(str(value) for value in response.vectors[0]) + "]"
                    neighbours = await session.execute(
                        text(
                            "SELECT p.episode_id, 1-(e.embedding <=> CAST(:q AS vector)) AS score "
                            "FROM episode_records p JOIN embeddings e ON e.object_id=p.episode_id "
                            "AND e.tenant_id=p.tenant_id AND e.object_type='episode' "
                            "JOIN messages m ON m.message_id=p.source_message_id "
                            "WHERE p.tenant_id=:t AND p.channel_type=:ct "
                            "AND p.channel_instance_id=:ci "
                            "AND p.subject_channel_user_id=ANY(CAST(:subjects AS text[])) "
                            "AND (m.occurred_at, coalesce(m.channel_sequence,-1), m.message_id) "
                            "< (:at, :seq, :message_id) AND p.expires_at > :at "
                            "AND (p.visibility='public' OR "
                            "(:direct AND p.subject_channel_user_id=:requester)) "
                            "AND NOT EXISTS (SELECT 1 FROM episode_source_blocks b "
                            "WHERE b.tenant_id=p.tenant_id AND b.reason_code <> 'private' AND "
                            "(b.message_id=p.source_message_id OR "
                            "b.message_id=p.context_message_id "
                            "OR EXISTS (SELECT 1 FROM episode_sources s "
                            "WHERE s.episode_id=p.episode_id AND s.message_id=b.message_id))) "
                            "AND e.model_id=:model AND e.model_revision=:revision "
                            "ORDER BY e.embedding <=> CAST(:q AS vector) LIMIT 20"
                        ),
                        {
                            "q": vector,
                            "t": item.tenant_id,
                            "ct": item.channel_type,
                            "ci": item.channel_instance_id,
                            "subjects": list(subjects),
                            "at": item.occurred_at,
                            "seq": item.channel_sequence
                            if item.channel_sequence is not None
                            else -1,
                            "message_id": item.message_id,
                            "direct": item.conversation_kind is ConversationKind.DIRECT,
                            "requester": item.sender_channel_user_id,
                            "model": self._embedding.model_id,
                            "revision": self._embedding.model_revision,
                        },
                    )
                    scores = {row[0]: float(row[1]) for row in neighbours}
                    for row in (
                        await session.scalars(
                            select(EpisodeRow).where(*scope, EpisodeRow.episode_id.in_(scores))
                        )
                    ).all():
                        found[row.episode_id] = (
                            _episode(row),
                            scores[row.episode_id] if scores[row.episode_id] >= 0.64 else 0.0,
                        )
                except Exception as exc:
                    await session.rollback()
                    LOGGER.warning("episode.semantic_recall_failed", error=str(exc))
            return tuple(found.values())

    async def private_context(self, *, item: PendingMessage) -> bool:
        async with self._factory() as session:
            return bool(
                await session.scalar(
                    select(
                        exists().where(
                            EpisodePrivacyRow.tenant_id == item.tenant_id,
                            EpisodePrivacyRow.conversation_id == item.conversation_id,
                            EpisodePrivacyRow.subject_channel_user_id
                            == item.sender_channel_user_id,
                        )
                    )
                )
            )

    async def release(self, *, item: PendingMessage) -> None:
        async with self._factory() as session:
            conversation = await session.scalar(
                select(ConversationRow)
                .where(
                    ConversationRow.conversation_id == item.conversation_id,
                    ConversationRow.tenant_id == item.tenant_id,
                    ConversationRow.channel_type == item.channel_type,
                    ConversationRow.channel_instance_id == item.channel_instance_id,
                )
                .with_for_update()
            )
            source = await session.get(MessageRow, item.message_id)
            if (
                conversation is None
                or source is None
                or source.conversation_id != item.conversation_id
                or source.sender_channel_user_id != item.sender_channel_user_id
            ):
                raise InvalidValueError("Privacy release has no authorized current-message source")
            await session.execute(
                delete(EpisodePrivacyRow).where(
                    EpisodePrivacyRow.conversation_id == item.conversation_id,
                    EpisodePrivacyRow.subject_channel_user_id == item.sender_channel_user_id,
                    EpisodePrivacyRow.tenant_id == item.tenant_id,
                )
            )
            await session.commit()
        LOGGER.info("episode.future_privacy_released", message_id=item.message_id)

    async def privatize(self, *, item: PendingMessage) -> None:
        async with self._factory() as session:
            conversation = await session.scalar(
                select(ConversationRow)
                .where(
                    ConversationRow.conversation_id == item.conversation_id,
                    ConversationRow.tenant_id == item.tenant_id,
                    ConversationRow.channel_type == item.channel_type,
                    ConversationRow.channel_instance_id == item.channel_instance_id,
                )
                .with_for_update()
            )
            source = await session.get(MessageRow, item.message_id)
            if (
                conversation is None
                or source is None
                or source.sender_channel_user_id != item.sender_channel_user_id
                or source.conversation_id != item.conversation_id
                or source.occurred_at != item.occurred_at
            ):
                raise InvalidValueError("Private context has no authorized source")
            await session.execute(
                insert(EpisodePrivacyRow)
                .values(
                    conversation_id=item.conversation_id,
                    subject_channel_user_id=item.sender_channel_user_id,
                    tenant_id=item.tenant_id,
                    source_message_id=item.message_id,
                )
                .on_conflict_do_nothing()
            )
            ids = (
                select(EpisodeSourceRow.episode_id)
                .join(MessageRow)
                .where(
                    MessageRow.conversation_id == item.conversation_id,
                    MessageRow.sender_channel_user_id == item.sender_channel_user_id,
                )
            )
            affected = (
                await session.scalars(
                    update(EpisodeRow)
                    .where(
                        EpisodeRow.tenant_id == item.tenant_id,
                        EpisodeRow.subject_channel_user_id == item.sender_channel_user_id,
                        EpisodeRow.episode_id.in_(ids),
                    )
                    .values(visibility="private")
                    .returning(EpisodeRow.episode_id)
                )
            ).all()
            sources = (
                await session.scalars(
                    select(EpisodeSourceRow.message_id).where(
                        EpisodeSourceRow.episode_id.in_(affected),
                    )
                )
            ).all()
            await self._block(
                session, [*sources, item.message_id], tenant=item.tenant_id, reason="private"
            )
            await session.commit()
        LOGGER.info("episode.privacy_restricted", message_id=item.message_id, count=len(affected))

    async def cleanup(self, *, tenant_id: str, channel_instance_id: str, now: datetime) -> int:
        async with self._factory() as session:
            candidates = (
                await session.execute(
                    select(EpisodeRow.episode_id, EpisodeRow.subject_identity_id)
                    .where(
                        EpisodeRow.tenant_id == tenant_id,
                        EpisodeRow.channel_instance_id == channel_instance_id,
                        EpisodeRow.expires_at <= now,
                    )
                    .order_by(EpisodeRow.expires_at, EpisodeRow.episode_id)
                    .limit(200)
                )
            ).all()
            for subject_identity_id in sorted({row.subject_identity_id for row in candidates}):
                await _lock_subject(
                    session, tenant_id=tenant_id, subject_identity_id=subject_identity_id
                )
            rows = (
                await session.scalars(
                    select(EpisodeRow)
                    .where(
                        EpisodeRow.tenant_id == tenant_id,
                        EpisodeRow.channel_instance_id == channel_instance_id,
                        EpisodeRow.expires_at <= now,
                        EpisodeRow.episode_id.in_([row.episode_id for row in candidates]),
                    )
                    .order_by(EpisodeRow.expires_at, EpisodeRow.episode_id)
                    .with_for_update()
                )
            ).all()
            count, _ = await self._remove(session, rows, tenant=tenant_id, reason="expired")
            await session.commit()
        if count:
            LOGGER.info("episode.expired", count=count)
        return count

    async def forget(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
    ) -> int:
        count, _ = await self.forget_with_counts(
            tenant_id=tenant_id,
            subject_identity_id=subject_identity_id,
            predicates=predicates,
            source_message_ids=(),
            fragments=(),
        )
        return count

    async def forget_with_counts(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
        source_message_ids: Sequence[str],
        fragments: Sequence[str],
    ) -> tuple[int, int]:
        cleaned = tuple(fragment.strip() for fragment in fragments if fragment.strip())
        all_episodes = not predicates or "episode" in predicates
        if not all_episodes and not source_message_ids and not cleaned:
            return (0, 0)
        async with self._factory() as session:
            await _lock_subject(
                session, tenant_id=tenant_id, subject_identity_id=subject_identity_id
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
                            MessageRow.message_id.in_(source_message_ids),
                        )
                    )
                ).all()
            )
            terms: list[ColumnElement[bool]] = [
                EpisodeRow.quote.contains(fragment, autoescape=True)
                | EpisodeRow.context_quote.contains(fragment, autoescape=True)
                for fragment in cleaned
            ]
            if sources:
                terms.extend(
                    [
                        EpisodeRow.source_message_id.in_(sources),
                        EpisodeRow.context_message_id.in_(sources),
                        select(EpisodeSourceRow.message_id)
                        .where(
                            EpisodeSourceRow.episode_id == EpisodeRow.episode_id,
                            EpisodeSourceRow.message_id.in_(sources),
                        )
                        .exists(),
                    ]
                )
            rows = (
                (
                    await session.scalars(
                        select(EpisodeRow)
                        .where(
                            EpisodeRow.tenant_id == tenant_id,
                            EpisodeRow.subject_identity_id == subject_identity_id,
                            or_(*terms) if not all_episodes else true(),
                        )
                        .order_by(EpisodeRow.episode_id)
                        .with_for_update()
                    )
                ).all()
                if all_episodes or terms
                else []
            )
            await self._block(session, sources, tenant=tenant_id, reason="forgotten")
            counts = await self._remove(session, rows, tenant=tenant_id, reason="forgotten")
            await session.commit()
        return counts

    async def _remove(
        self,
        session: AsyncSession,
        rows: Sequence[EpisodeRow],
        *,
        tenant: str,
        reason: str,
    ) -> tuple[int, int]:
        ids = [row.episode_id for row in rows]
        if not ids:
            return (0, 0)
        sources = (
            await session.scalars(
                select(EpisodeSourceRow.message_id).where(
                    EpisodeSourceRow.episode_id.in_(ids),
                )
            )
        ).all()
        if not self._agent:
            raise InvalidValueError("Agent identity is required to purge derived episode replies")
        conversation_ids = (
            await session.scalars(
                select(MessageRow.conversation_id).where(
                    MessageRow.message_id.in_(sources),
                )
            )
        ).all()
        derived = (
            await session.scalars(
                select(MessageRow.message_id).where(
                    MessageRow.conversation_id.in_(conversation_ids),
                    MessageRow.sender_channel_user_id == self._agent,
                )
            )
        ).all()
        sources = [*sources, *derived]
        await self._block(session, sources, tenant=tenant, reason=reason)
        result = cast(
            CursorResult[Any],
            await session.execute(
                text(
                    "DELETE FROM embeddings WHERE tenant_id=:t AND "
                    "((object_type='episode' AND object_id=ANY(CAST(:ids AS text[]))) "
                    "OR (object_type='message' AND object_id=ANY(CAST(:sources AS text[]))))"
                ),
                {"t": tenant, "ids": ids, "sources": list(sources)},
            ),
        )
        await session.execute(
            delete(EpisodeRow).where(EpisodeRow.episode_id.in_(ids), EpisodeRow.tenant_id == tenant)
        )
        return (len(ids), int(result.rowcount or 0))

    @staticmethod
    async def _block(
        session: AsyncSession, ids: Sequence[str], *, tenant: str, reason: str
    ) -> None:
        if ids:
            await session.execute(
                insert(EpisodeSourceBlockRow)
                .values(
                    [
                        {"message_id": message_id, "tenant_id": tenant, "reason_code": reason}
                        for message_id in sorted(set(ids))
                    ]
                )
                .on_conflict_do_update(
                    index_elements=["message_id"],
                    set_={"reason_code": reason},
                    where=EpisodeSourceBlockRow.reason_code == "private",
                )
            )
