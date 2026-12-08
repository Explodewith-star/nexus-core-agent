"""Scoped names and delivery-confirmed relationships, all within the caller's transaction."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import (
    Text,
    and_,
    bindparam,
    cast,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.mind import REFLECTION_INJECT_LIMIT
from nexus.modules.conversation.application.social import SocialContext
from nexus.modules.conversation.domain.mind import (
    Reflection,
    Relationship,
    count_hostility,
    parse_appraisal,
)
from nexus.modules.conversation.domain.social import (
    SOCIAL_RULES,
    STICKER_DELIVERY_PREFIX,
    SocialScope,
    confirmed_relationship,
    introduction_name,
    name_directive,
    proposed_name,
)
from nexus.modules.conversation.domain.world_state import (
    AgentQuestionAsked,
    ConversationState,
    reduce,
)
from nexus.modules.conversation.infrastructure.models import (
    AgentReflectionRow,
    AgentReflectionSourceRow,
    ConversationRow,
    EpisodeRow,
    EpisodeSourceBlockRow,
    EpisodeSourceRow,
    MessageRow,
    PersonAliasRow,
    PersonaRoleBindingRow,
    PersonaRoleGrantRow,
    RelationshipStateRow,
    SocialDeliveryRow,
    SocialDeliverySourceRow,
    SocialNameRow,
    SocialRelationshipRow,
)
from nexus.modules.knowledge.api import redact_memory_text
from nexus.shared.domain.errors import InvalidValueError

LOGGER = structlog.get_logger(__name__)


def _text(content: Mapping[str, Any]) -> str:
    parts = content.get("parts", [])
    if not isinstance(parts, list):
        return ""
    return (
        "\n".join(
            part["text"]
            for part in parts
            if isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        )
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .strip()
    )


def _delivery_part(content: Mapping[str, Any]) -> tuple[str, bool]:
    body = _text(content)
    parts = content.get("parts")
    if body or not isinstance(parts, list):
        return body, False
    ids = {
        md5.lower()
        for part in parts
        if isinstance(part, dict)
        and part.get("type") == "image"
        and part.get("is_sticker") is True
        and isinstance(md5 := part.get("sticker_md5"), str)
        and len(md5) == 32
        and all(ch in "0123456789abcdefABCDEF" for ch in md5)
    }
    return (STICKER_DELIVERY_PREFIX + next(iter(ids)), True) if len(ids) == 1 else ("", False)


def _key(scope: SocialScope) -> dict[str, str]:
    return {
        "tenant_id": scope.tenant_id,
        "channel_type": scope.channel_type,
        "channel_instance_id": scope.channel_instance_id,
        "agent_id": scope.agent_id,
        "user_id": scope.user_id,
    }


def _relationship(row: SocialRelationshipRow | RelationshipStateRow | None) -> Relationship:
    if row is None:
        return Relationship()
    return Relationship(
        familiarity=row.familiarity,
        warmth=row.warmth,
        attitude=row.attitude,
        interaction_count=row.interaction_count,
        last_interaction_at=row.last_interaction_at,
        stonewalled_until=row.stonewalled_until,
    )


async def _observed_scopes(session: AsyncSession, user_id: str) -> list[tuple[str, str, str]]:
    rows = (
        await session.execute(
            select(
                ConversationRow.tenant_id,
                ConversationRow.channel_type,
                ConversationRow.channel_instance_id,
            )
            .join(MessageRow, MessageRow.conversation_id == ConversationRow.conversation_id)
            .where(MessageRow.sender_channel_user_id == user_id)
            .distinct()
            .limit(2)
        )
    ).all()
    return [(row[0], row[1], row[2]) for row in rows]


class SqlSocialRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _state(self, scope: SocialScope) -> SocialRelationshipRow:
        """取（必要时先建）这个人在这套渠道坐标下的关系状态。

        2026-11-25 移除了一段"从 ``relationship_states`` 迁继承度"的兜底：
        那张遗留表**0 行且写入已冻结**，这段代码每次新建关系都白跑两条查询
        （遗忘检查 + 跨作用域探测），永远命中不到数据。真要迁历史数据，
        应当是一次性脚本而不是常驻在热路径里。
        """
        key = _key(scope)
        await self._session.execute(
            pg_insert(SocialRelationshipRow)
            .values(**key, familiarity=0, warmth=0, attitude=0, interaction_count=0)
            .on_conflict_do_nothing()
        )
        row = await self._session.get(SocialRelationshipRow, key, with_for_update=True)
        if row is None:
            raise InvalidValueError("社交状态初始化后未找到对应记录")
        return row

    async def context(
        self,
        scope: SocialScope,
        *,
        message_ids: Sequence[str],
        at: datetime,
        require_reflection_sources: bool = False,
    ) -> SocialContext:
        await self._session.flush()
        conversation = await self._session.get(ConversationRow, scope.conversation_id)
        if (
            conversation is None
            or (conversation.tenant_id, conversation.channel_type, conversation.channel_instance_id)
            != (scope.tenant_id, scope.channel_type, scope.channel_instance_id)
            or (conversation.kind == "direct") != scope.direct
        ):
            raise InvalidValueError("社交上下文与真实会话范围不匹配")
        messages = (
            await self._session.scalars(
                select(MessageRow)
                .where(MessageRow.message_id.in_(message_ids))
                .order_by(
                    MessageRow.occurred_at,
                    func.coalesce(MessageRow.channel_sequence, -1),
                    MessageRow.message_id,
                )
            )
        ).all()
        for message in messages:
            await self._observe_name(scope, message, at=at)
        state = await self._state(scope)
        relationship = _relationship(state).settle(now=at)
        name_events = (
            await self._session.scalars(
                select(SocialNameRow)
                .join(MessageRow, SocialNameRow.source_message_id == MessageRow.message_id)
                .where(
                    *[getattr(SocialNameRow, key) == value for key, value in _key(scope).items()],
                    or_(
                        SocialNameRow.conversation_id == scope.conversation_id,
                        and_(SocialNameRow.private.is_(True), literal(scope.direct)),
                    ),
                    or_(SocialNameRow.private.is_(False), literal(scope.direct)),
                    SocialNameRow.occurred_at <= at,
                    tuple_(
                        MessageRow.occurred_at,
                        func.coalesce(MessageRow.channel_sequence, -1),
                        MessageRow.message_id,
                    )
                    <= (
                        messages[-1].occurred_at,
                        messages[-1].channel_sequence
                        if messages[-1].channel_sequence is not None
                        else -1,
                        messages[-1].message_id,
                    )
                    if messages
                    else literal(True),
                    ~exists().where(
                        EpisodeSourceBlockRow.message_id == SocialNameRow.source_message_id,
                        EpisodeSourceBlockRow.reason_code == "forgotten",
                    ),
                )
                .order_by(
                    SocialNameRow.occurred_at.desc(),
                    func.coalesce(MessageRow.channel_sequence, -1).desc(),
                    SocialNameRow.source_message_id.desc(),
                )
                .limit(50)
            )
        ).all()
        alias = None
        rejected_names: set[str] = set()
        for event in name_events:
            if not event.accepted and event.name:
                rejected_names.add(event.name)
            elif event.name not in rejected_names:
                alias = event
                break
        text = SOCIAL_RULES
        ref = quote = ""
        if rejected_names:
            text += (
                "\n本人拒绝的称呼：" + "、".join(sorted(rejected_names)) + "；不得使用或反复提议。"
            )
        if alias is not None:
            if alias.accepted:
                quote = f"当前用户本人允许在当前场合被称作「{alias.name}」。"
                ref = f"msg:{alias.source_message_id}"
                # Admit only the authorized naming metadata, never another chat's raw message.
                if alias.conversation_id != scope.conversation_id:
                    ref = "doc:scoped-accepted-name"
                text += "\n" + quote + "日常自然使用，不必每句喊名字。"
            else:
                text += "\n对方已撤回本场合的旧称呼，必须停用，不复用旧别名。"
        reflections: tuple[Reflection, ...] = ()
        if scope.direct:
            has_blocked_sources = (
                select(AgentReflectionSourceRow.reflection_id)
                .join(
                    EpisodeSourceBlockRow,
                    EpisodeSourceBlockRow.message_id == AgentReflectionSourceRow.message_id,
                )
                .where(AgentReflectionSourceRow.reflection_id == AgentReflectionRow.reflection_id)
                .exists()
            )
            has_sources = (
                select(AgentReflectionSourceRow.reflection_id)
                .where(AgentReflectionSourceRow.reflection_id == AgentReflectionRow.reflection_id)
                .exists()
            )
            reflection_query = (
                select(AgentReflectionRow)
                .join(
                    ConversationRow,
                    ConversationRow.conversation_id == AgentReflectionRow.conversation_id,
                )
                .where(
                    AgentReflectionRow.agent_id == scope.agent_id,
                    AgentReflectionRow.subject_id == scope.user_id,
                    AgentReflectionRow.scope == "person",
                    ConversationRow.tenant_id == scope.tenant_id,
                    ConversationRow.channel_type == scope.channel_type,
                    ConversationRow.channel_instance_id == scope.channel_instance_id,
                    ConversationRow.kind == "direct",
                    AgentReflectionRow.created_at <= at,
                    AgentReflectionRow.created_at >= at - timedelta(days=7),
                    ~has_blocked_sources,
                )
                .order_by(
                    AgentReflectionRow.created_at.desc(),
                    AgentReflectionRow.reflection_id.desc(),
                )
                .limit(REFLECTION_INJECT_LIMIT * 4)
            )
            if require_reflection_sources:
                reflection_query = reflection_query.where(has_sources)
            rows = (await self._session.scalars(reflection_query)).all()
            rows = rows[:REFLECTION_INJECT_LIMIT]
            source_rows = (
                (
                    await self._session.execute(
                        select(
                            AgentReflectionSourceRow.reflection_id,
                            AgentReflectionSourceRow.message_id,
                            ConversationRow.tenant_id,
                            ConversationRow.channel_type,
                            ConversationRow.channel_instance_id,
                        )
                        .join(
                            MessageRow,
                            MessageRow.message_id == AgentReflectionSourceRow.message_id,
                        )
                        .join(
                            ConversationRow,
                            ConversationRow.conversation_id == MessageRow.conversation_id,
                        )
                        .where(
                            AgentReflectionSourceRow.reflection_id.in_(
                                [row.reflection_id for row in rows]
                            )
                        )
                        .order_by(AgentReflectionSourceRow.message_id)
                    )
                ).all()
                if rows
                else ()
            )
            sources_by_reflection: dict[int, list[str]] = {}
            scope_mismatch: set[int] = set()
            for (
                reflection_id,
                message_id,
                tenant_id,
                channel_type,
                channel_instance_id,
            ) in source_rows:
                sources_by_reflection.setdefault(reflection_id, []).append(message_id)
                if (tenant_id, channel_type, channel_instance_id) != (
                    scope.tenant_id,
                    scope.channel_type,
                    scope.channel_instance_id,
                ):
                    scope_mismatch.add(reflection_id)
            rows = [
                row
                for row in rows
                if row.reflection_id not in scope_mismatch
                and (not require_reflection_sources or sources_by_reflection.get(row.reflection_id))
            ]
            reflections = tuple(
                Reflection(
                    insight=row.insight,
                    confidence=row.confidence,
                    created_at=row.created_at,
                    source_message_ids=tuple(sources_by_reflection.get(row.reflection_id, ())),
                )
                for row in rows
            )
        return SocialContext(
            relationship=relationship,
            text=text,
            evidence_ref=ref,
            evidence_text=quote,
            reflections=reflections,
        )

    async def _observe_name(self, scope: SocialScope, message: MessageRow, *, at: datetime) -> None:
        conversation = await self._session.get(ConversationRow, message.conversation_id)
        if (
            conversation is None
            or message.sender_channel_user_id != scope.user_id
            or message.conversation_id != scope.conversation_id
            or message.occurred_at > at
            or (conversation.tenant_id, conversation.channel_type, conversation.channel_instance_id)
            != (scope.tenant_id, scope.channel_type, scope.channel_instance_id)
        ):
            raise InvalidValueError("社交来源主体或会话范围不匹配")
        block = await self._session.get(EpisodeSourceBlockRow, message.message_id)
        if block is not None and block.reason_code == "forgotten":
            return
        text = _text(message.content)
        previous = await self._session.scalar(
            select(MessageRow)
            .where(
                MessageRow.conversation_id == scope.conversation_id,
                tuple_(
                    MessageRow.occurred_at,
                    func.coalesce(MessageRow.channel_sequence, -1),
                    MessageRow.message_id,
                )
                < (
                    message.occurred_at,
                    message.channel_sequence if message.channel_sequence is not None else -1,
                    message.message_id,
                ),
            )
            .order_by(
                MessageRow.occurred_at.desc(),
                func.coalesce(MessageRow.channel_sequence, -1).desc(),
                MessageRow.message_id.desc(),
            )
            .limit(1)
        )
        proposal = ""
        addressed = False
        if previous is not None and previous.sender_channel_user_id == scope.agent_id:
            addressed = bool(
                await self._session.scalar(
                    select(
                        exists().where(
                            SocialDeliveryRow.received_ids.contains([previous.message_id]),
                            *[
                                getattr(SocialDeliveryRow, key) == value
                                for key, value in _key(scope).items()
                            ],
                            SocialDeliveryRow.conversation_id == scope.conversation_id,
                        )
                    )
                )
            )
        if (
            previous is not None
            and previous.sender_channel_user_id == scope.agent_id
            and message.occurred_at - previous.occurred_at <= timedelta(minutes=10)
            and (
                scope.direct
                or addressed
                or any(
                    isinstance(mention, dict) and mention.get("channel_user_id") == scope.user_id
                    for mention in previous.content.get("mentions", [])
                )
            )
        ):
            proposal = proposed_name(_text(previous.content))
        try:
            directive = name_directive(text, proposed=proposal)
        except InvalidValueError as error:
            LOGGER.warning(
                "social.name_rejected", message_id=message.message_id, reason_code=error.code
            )
            return
        if directive is None:
            await self._observe_introduction(scope, message, text=text)
            return
        if redact_memory_text(directive.name) != directive.name:
            LOGGER.warning(
                "social.name_rejected",
                message_id=message.message_id,
                reason_code="private_identifier",
            )
            return
        await self._session.execute(
            pg_insert(SocialNameRow)
            .values(
                source_message_id=message.message_id,
                **_key(scope),
                conversation_id=scope.conversation_id,
                name=directive.name,
                accepted=directive.accepted,
                private=directive.private or scope.direct,
                occurred_at=message.occurred_at,
            )
            .on_conflict_do_nothing()
        )

    async def _observe_introduction(
        self, scope: SocialScope, message: MessageRow, *, text: str
    ) -> None:
        """「这位是洋哥 @李孬蛋」「以后叫他洋哥」→ 给**被 @ 的那个人**记一个称呼。

        **为什么必须单独一条**：``name_directive`` 只处理"给自己起名"。
        真实事故（2026-11-11）：用户在群里说「给你介绍一下 以后叫他洋哥 @李孬蛋」，
        她当场应上了，**隔天被问「洋哥是谁」就完全不认识**——因为那句话里
        没有任何一条路径把它变成"洋哥 = 李孬蛋"的持久记录
        （`social_names`、`fact_records`、`memory_candidates` 搜"洋"全是 0）。

        信任口径：介绍是**公开场合的命名**，按可接受处理（``accepted=True``），
        但只在群里、且必须能落到具体的被 @ 对象；落不到人就不写——
        宁可少记一个昵称，也不要把名字挂到错的人头上。
        """
        alias = introduction_name(text)
        if not alias:
            return
        if redact_memory_text(alias) != alias:
            LOGGER.warning(
                "social.name_rejected",
                message_id=message.message_id,
                reason_code="private_identifier",
            )
            return
        mentioned = {
            str(mention.get("channel_user_id"))
            for mention in (message.content.get("mentions") or ())
            if isinstance(mention, dict) and mention.get("channel_user_id")
        }
        targets = [item for item in mentioned if item not in {scope.user_id, scope.agent_id}]
        if not targets:
            # 只有名字没有对象：「洋哥」可能是任何一个人。不猜。
            LOGGER.info(
                "social.introduction_unresolved",
                message_id=message.message_id,
                name=alias,
            )
            return
        for target in targets:
            await self._session.execute(
                pg_insert(SocialNameRow)
                .values(
                    source_message_id=message.message_id,
                    **_key(scope),
                    user_id=target,
                    conversation_id=scope.conversation_id,
                    name=alias,
                    accepted=True,
                    private=False,
                    occurred_at=message.occurred_at,
                )
                .on_conflict_do_nothing()
            )

    async def queue(
        self,
        scope: SocialScope,
        *,
        response_id: str,
        source_message_id: str,
        source_message_ids: Sequence[str] = (),
        parts: Sequence[str],
        appraisal: str,
        queued_at: datetime,
        track_relationship: bool = True,
        track_question_obligation: bool = False,
        role_context_used: bool = False,
    ) -> None:
        if not parts or scope.user_id == scope.agent_id:
            raise InvalidValueError("有效互动必须有对端和发送内容")
        source_ids = sorted({source_message_id, *source_message_ids})
        valid_sources = set(
            (
                await self._session.scalars(
                    select(MessageRow.message_id)
                    .join(
                        ConversationRow,
                        ConversationRow.conversation_id == MessageRow.conversation_id,
                    )
                    .where(
                        MessageRow.message_id.in_(source_ids),
                        ConversationRow.tenant_id == scope.tenant_id,
                        ConversationRow.channel_type == scope.channel_type,
                        ConversationRow.channel_instance_id == scope.channel_instance_id,
                    )
                )
            ).all()
        )
        if valid_sources != set(source_ids):
            raise InvalidValueError("回复因果来源缺失或跨租户／渠道")
        expired = await self._session.execute(
            update(SocialDeliveryRow)
            .where(
                SocialDeliveryRow.tenant_id == scope.tenant_id,
                SocialDeliveryRow.status == "pending",
                SocialDeliveryRow.queued_at < queued_at - timedelta(hours=24),
            )
            .values(expected_parts=[], status="expired")
            .returning(SocialDeliveryRow.response_id)
        )
        if expired_ids := expired.scalars().all():
            LOGGER.warning("social.confirmation_expired", unconfirmed_turns=len(expired_ids))
        await self._session.execute(
            pg_insert(SocialDeliveryRow)
            .values(
                response_id=response_id,
                source_message_id=source_message_id,
                **_key(scope),
                conversation_id=scope.conversation_id,
                expected_parts=[
                    part.replace("\r\n", "\n").replace("\r", "\n").strip() for part in parts
                ],
                received_ids=[],
                appraisal=appraisal,
                queued_at=queued_at,
                track_relationship=track_relationship,
                track_question_obligation=track_question_obligation,
                role_context_used=role_context_used,
            )
            .on_conflict_do_nothing()
        )
        await self._session.execute(
            pg_insert(SocialDeliverySourceRow)
            .values(
                [
                    {"response_id": response_id, "message_id": message_id}
                    for message_id in source_ids
                ]
            )
            .on_conflict_do_nothing()
        )

    async def confirm(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        agent_id: str,
        conversation_id: str,
        message_id: str,
        occurred_at: datetime,
        content: Mapping[str, Any],
    ) -> None:
        await self._session.flush()
        body, is_sticker = _delivery_part(content)
        parts = content.get("parts")
        is_voice = isinstance(parts, list) and any(
            isinstance(part, Mapping) and part.get("type") == "voice" for part in parts
        )
        if not body and not is_voice:
            return
        message = await self._session.get(MessageRow, message_id)
        conversation = await self._session.get(ConversationRow, conversation_id)
        if (
            message is None
            or conversation is None
            or message.sender_channel_user_id != agent_id
            or message.conversation_id != conversation_id
            or message.occurred_at != occurred_at
            or _delivery_part(message.content) != (body, is_sticker)
            or (conversation.tenant_id, conversation.channel_type, conversation.channel_instance_id)
            != (tenant_id, channel_type, channel_instance_id)
        ):
            raise InvalidValueError("送达确认必须来自同渠道实例的Agent自身消息回采")
        if await self._session.scalar(
            select(exists().where(SocialDeliveryRow.received_ids.contains([message_id])))
        ):
            return
        pending = (
            await self._session.scalars(
                select(SocialDeliveryRow)
                .where(
                    SocialDeliveryRow.tenant_id == tenant_id,
                    SocialDeliveryRow.channel_type == channel_type,
                    SocialDeliveryRow.channel_instance_id == channel_instance_id,
                    SocialDeliveryRow.agent_id == agent_id,
                    SocialDeliveryRow.conversation_id == conversation_id,
                    SocialDeliveryRow.delivered_at.is_(None),
                    SocialDeliveryRow.status == "pending",
                    SocialDeliveryRow.queued_at >= occurred_at - timedelta(hours=24),
                    SocialDeliveryRow.queued_at <= occurred_at + timedelta(seconds=1),
                )
                .order_by(SocialDeliveryRow.queued_at, SocialDeliveryRow.response_id)
                .limit(100)
                .with_for_update()
            )
        ).all()
        matching = [
            row
            for row in pending
            if message_id not in row.received_ids
            and len(row.received_ids) < len(row.expected_parts)
            and body == row.expected_parts[len(row.received_ids)].strip()
            and is_sticker == body.startswith(STICKER_DELIVERY_PREFIX)
        ]
        if any(row.role_context_used for row in (pending if is_voice else matching)):
            # Protected reply echoes must never become an independent source of the role.
            message.memory_learning_blocked = True
            await self._session.execute(
                pg_insert(EpisodeSourceBlockRow)
                .values(message_id=message_id, tenant_id=tenant_id, reason_code="private")
                .on_conflict_do_nothing()
            )
        if len(matching) > 1:
            LOGGER.warning(
                "social.confirmation_ambiguous",
                message_id=message_id,
                candidate_count=len(matching),
            )
            return
        if not matching:
            return
        row = matching[0]
        row.received_ids = [*row.received_ids, message_id]
        if len(row.received_ids) == len(row.expected_parts):
            track_question = row.track_question_obligation and any(
                "?" in part or "？" in part for part in row.expected_parts
            )
            if row.track_relationship:
                scope = SocialScope(
                    tenant_id=tenant_id,
                    channel_type=channel_type,
                    channel_instance_id=channel_instance_id,
                    agent_id=agent_id,
                    user_id=row.user_id,
                    conversation_id=conversation_id,
                    direct=False,
                )
                state = await self._state(scope)
                source = await self._session.get(MessageRow, row.source_message_id)
                after = confirmed_relationship(
                    _relationship(state),
                    appraisal=parse_appraisal(row.appraisal),
                    at=occurred_at,
                    hostile=source is not None and count_hostility(_text(source.content)) >= 2,
                )
                for field in (
                    "familiarity",
                    "warmth",
                    "attitude",
                    "interaction_count",
                    "last_interaction_at",
                    "stonewalled_until",
                ):
                    setattr(state, field, getattr(after, field))
            row.delivered_at = occurred_at
            row.status = "delivered"
            row.expected_parts = []
            if track_question:
                current = await self._session.scalar(
                    select(ConversationRow)
                    .where(ConversationRow.conversation_id == conversation_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if current is None:
                    raise InvalidValueError("确认Agent问题时会话不存在")
                world_state = reduce(
                    ConversationState.from_dict(current.state or {}),
                    AgentQuestionAsked(
                        message_id=message_id,
                        channel_user_id=row.user_id,
                        asked_at=occurred_at,
                    ),
                )
                snapshot = world_state.to_dict()
                snapshot.pop("group_paused_until")
                await self._session.execute(
                    update(ConversationRow)
                    .where(ConversationRow.conversation_id == conversation_id)
                    .values(state=ConversationRow.state.op("||")(snapshot))
                )


def _name_match(alias: str, haystack: str) -> int:
    """这句话里提到这个称呼了吗。返回匹配强度：0 = 原名命中，1 = 短叫法命中，-1 = 没命中。

    真人不会用全称说话：库里存的是「羊驼大王」，用户问的是「羊驼是谁」。
    只做正向包含的话，一半的别名永远匹配不上——这正是 2026-11-24
    「问羊驼是谁她答不知道」的那一半原因。

    放宽的边界（两条同时满足，宁可漏也不能乱认）：

    * 前缀至少两个字（一个字的匹配全是噪声）；
    * 前缀不少于全名的**一半**长度（「羊驼」/「羊驼大王」= 50% 可以，
      「冬天」/「冬天的大粉丝」= 33% 不行——那多半是在说天气）。

    返回强度而不是布尔：同一个人既有「茶云」又有「茶云萝莉」时，
    用户说「茶云」就该用「茶云」这个名字回话，而不是把长名字扣上去。
    """
    if alias in haystack:
        return 0
    for length in range(len(alias) - 1, 1, -1):
        if length * 2 < len(alias):
            break
        if alias[:length] in haystack:
            return 1
    return -1


class SqlNamedPeopleQuery:
    """「这句话里提到了这个群认识的谁」（P7-R4）。

    只做**名字 → 渠道身份**的映射，不碰画像：画像属于知识模块，
    这里去读它的表就是跨模块耦合。

    匹配规则刻意朴素：名字归一化（去空格）后做**子串包含**。
    不做分词/模糊匹配——昵称往往两三个字，模糊匹配会把「老王」和「老王家」
    混在一起，而认错人的代价比少认一次高得多（真实事故：被问「洋哥是谁」
    答「真没想起来，我确实没见过这人」）。

    **数据源是 ``person_aliases`` + ``channel_identities.display_name``，
    不是 ``social_names``**（2026-11-24 修）。原来的实现只读 ``social_names``，
    而那张表是"本人许可的称呼"（模型顺手学到的），实测全表只有 5 行、
    3 行是句子碎片（「了我为啥不来」「呢」）、且按会话隔离；
    真正干净、跨会话的称呼关系在 ``person_aliases``（22 行）。
    症状：问「少萝是谁」「羊驼是谁」她答不知道——两个名字都在
    ``person_aliases`` 里，却永远进不了这个名字检测。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def people_named_in(
        self,
        *,
        conversation_id: str,
        text: str,
        any_conversation: bool = False,
    ) -> Sequence[tuple[str, str]]:
        """这句话提到了谁。

        ``any_conversation=True`` 时不限于"在这个会话说过话的人"——私聊问
        「X 是谁」用的就是它：X 可能从没在这个私聊里出现过，而"认得"和
        "在这里说过话"是两件事。群聊**必须**保持会话内（R1 红线：
        别的群的人不该被搬进这个群）。
        """
        haystack = (text or "").replace(" ", "")
        if not haystack:
            return ()
        async with self._session_factory() as session:
            rows = await self._candidates(
                session, conversation_id=conversation_id, any_conversation=any_conversation
            )

        picked: dict[str, tuple[int, int, str]] = {}
        for name, user_id in rows:
            cleaned = (name or "").strip()
            if not cleaned or not user_id:
                continue
            strength = _name_match(cleaned, haystack)
            if strength < 0:
                continue
            # 排序键：先看匹配强度（原名优先），再看名字长度（长的更具体）。
            key = (strength, -len(cleaned), cleaned)
            if user_id not in picked or key < picked[user_id]:
                picked[user_id] = key
        return tuple(
            sorted(
                ((key[2], uid) for uid, key in picked.items()),
                key=lambda item: (0 if item[0] in haystack else 1, -len(item[0])),
            )
        )

    @staticmethod
    async def _candidates(
        session: AsyncSession, *, conversation_id: str, any_conversation: bool = False
    ) -> Sequence[tuple[str, str]]:
        """这个人所有的称呼（可选：只取在本会话说过话的人）。

        两个约束，都是刻意的：

        * **默认只取"在这个会话说过话"的人**：``person_aliases`` 是跨会话的，
          直接拿去匹配会把别的群的人搬进这个群的对话里（R1 红线）。
          用 ``messages`` 而不是 ``person_encounters``：前者一定完整，
          后者是"第一次见"时写的，观察任务失败时可能缺行。
        * **只读 ``person_aliases``**：显示名在入库时已经被绑成别名
          （``naming.SpeakerNaming`` 把 ≤12 字的 display_name 绑给本人），
          再跨模块去读 ``channel_identities`` 只会破坏分层契约。
        """
        conversation = (
            select(ConversationRow.tenant_id, ConversationRow.channel_instance_id)
            .where(ConversationRow.conversation_id == conversation_id)
            .subquery()
        )
        stmt = select(PersonAliasRow.alias, PersonAliasRow.channel_user_id).where(
            PersonAliasRow.tenant_id.in_(select(conversation.c.tenant_id)),
            PersonAliasRow.channel_instance_id.in_(select(conversation.c.channel_instance_id)),
            PersonAliasRow.valid_to.is_(None),
        )
        if not any_conversation:
            seen_here = select(MessageRow.sender_channel_user_id).where(
                MessageRow.conversation_id == conversation_id,
                MessageRow.sender_channel_user_id.is_not(None),
            )
            stmt = stmt.where(PersonAliasRow.channel_user_id.in_(seen_here))
        return tuple((await session.execute(stmt)).all())


class SqlSocialForgetter:
    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        lookup: Callable[[str, str], Awaitable[tuple[str, str, str] | None]],
    ) -> None:
        self._factory = factory
        self._lookup = lookup

    async def forget(
        self, *, tenant_id: str, subject_identity_id: str, predicates: Sequence[str]
    ) -> int:
        if predicates and not set(predicates) & {"nickname", "social", "relationship"}:
            return 0
        identity = await self._lookup(tenant_id, subject_identity_id)
        if identity is None:
            raise InvalidValueError("遗忘主体身份不存在")
        async with self._factory() as session:
            count = 0
            scope_conversations = select(ConversationRow.conversation_id).where(
                ConversationRow.tenant_id == tenant_id,
                ConversationRow.channel_type == identity[0],
                ConversationRow.channel_instance_id == identity[1],
            )
            if not predicates or set(predicates) & {"social", "relationship"}:
                revoked_at = func.now()
                bindings = (
                    await session.scalars(
                        update(PersonaRoleBindingRow)
                        .where(
                            PersonaRoleBindingRow.tenant_id == tenant_id,
                            PersonaRoleBindingRow.channel_type == identity[0],
                            PersonaRoleBindingRow.channel_instance_id == identity[1],
                            PersonaRoleBindingRow.subject_id == identity[2],
                            PersonaRoleBindingRow.revoked_at.is_(None),
                        )
                        .values(revoked_at=revoked_at)
                        .returning(PersonaRoleBindingRow.binding_id)
                    )
                ).all()
                if bindings:
                    await session.execute(
                        update(PersonaRoleGrantRow)
                        .where(
                            PersonaRoleGrantRow.binding_id.in_(bindings),
                            PersonaRoleGrantRow.revoked_at.is_(None),
                        )
                        .values(revoked_at=revoked_at)
                    )
                    count += len(bindings)
                legacy_agents = (
                    await session.scalars(
                        select(SocialRelationshipRow.agent_id).where(
                            SocialRelationshipRow.tenant_id == tenant_id,
                            SocialRelationshipRow.channel_type == identity[0],
                            SocialRelationshipRow.channel_instance_id == identity[1],
                            SocialRelationshipRow.user_id == identity[2],
                        )
                    )
                ).all()
                if await _observed_scopes(session, identity[2]) == [
                    (tenant_id, identity[0], identity[1])
                ]:
                    removed = await session.execute(
                        delete(RelationshipStateRow)
                        .where(
                            RelationshipStateRow.channel_user_id == identity[2],
                            RelationshipStateRow.agent_id.in_(legacy_agents),
                        )
                        .returning(RelationshipStateRow.agent_id)
                    )
                    count += len(removed.all())
                if not predicates:
                    await session.execute(
                        pg_insert(EpisodeSourceBlockRow)
                        .from_select(
                            ["message_id", "tenant_id", "reason_code"],
                            select(
                                MessageRow.message_id, literal(tenant_id), literal("forgotten")
                            ).where(
                                MessageRow.conversation_id.in_(scope_conversations),
                                MessageRow.sender_channel_user_id == identity[2],
                            ),
                        )
                        .on_conflict_do_update(
                            index_elements=[EpisodeSourceBlockRow.message_id],
                            set_={"reason_code": "forgotten"},
                        )
                    )
                    await session.execute(
                        text(
                            "DELETE FROM embeddings e USING messages m, conversations c "
                            "WHERE e.tenant_id=:t AND e.object_type='message' "
                            "AND e.object_id=m.message_id "
                            "AND m.conversation_id=c.conversation_id AND c.tenant_id=:t "
                            "AND c.channel_type=:ct AND c.channel_instance_id=:ci "
                            "AND m.sender_channel_user_id=:u"
                        ),
                        {"t": tenant_id, "ct": identity[0], "ci": identity[1], "u": identity[2]},
                    )
            names = (
                await session.scalars(
                    select(SocialNameRow.name).where(
                        SocialNameRow.tenant_id == tenant_id,
                        SocialNameRow.channel_type == identity[0],
                        SocialNameRow.channel_instance_id == identity[1],
                        SocialNameRow.user_id == identity[2],
                        SocialNameRow.name != "",
                    )
                )
            ).all()
            if names:
                agents = select(SocialNameRow.agent_id).where(
                    SocialNameRow.tenant_id == tenant_id,
                    SocialNameRow.user_id == identity[2],
                    SocialNameRow.channel_instance_id == identity[1],
                    SocialNameRow.channel_type == identity[0],
                )
                old_sources = (
                    await session.scalars(
                        select(MessageRow.message_id).where(
                            MessageRow.conversation_id.in_(scope_conversations),
                            or_(
                                MessageRow.sender_channel_user_id == identity[2],
                                MessageRow.sender_channel_user_id.in_(agents),
                            ),
                            or_(
                                *(
                                    cast(MessageRow.content, Text).contains(name, autoescape=True)
                                    for name in names
                                )
                            ),
                        )
                    )
                ).all()
                for source_id in old_sources:
                    await session.execute(
                        pg_insert(EpisodeSourceBlockRow)
                        .values(
                            message_id=source_id,
                            tenant_id=tenant_id,
                            reason_code="forgotten",
                        )
                        .on_conflict_do_update(
                            index_elements=[EpisodeSourceBlockRow.message_id],
                            set_={"reason_code": "forgotten"},
                        )
                    )
                if old_sources:
                    await session.execute(
                        text(
                            "DELETE FROM embeddings WHERE tenant_id=:t AND object_type='message' "
                            "AND object_id IN :ids"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"t": tenant_id, "ids": old_sources},
                    )
                    episode_ids = (
                        await session.scalars(
                            select(EpisodeRow.episode_id).where(
                                EpisodeRow.tenant_id == tenant_id,
                                EpisodeRow.channel_type == identity[0],
                                EpisodeRow.channel_instance_id == identity[1],
                                EpisodeRow.subject_channel_user_id == identity[2],
                                or_(
                                    EpisodeRow.source_message_id.in_(old_sources),
                                    EpisodeRow.episode_id.in_(
                                        select(EpisodeSourceRow.episode_id).where(
                                            EpisodeSourceRow.message_id.in_(old_sources)
                                        )
                                    ),
                                ),
                            )
                        )
                    ).all()
                    if episode_ids:
                        await session.execute(
                            text(
                                "DELETE FROM embeddings WHERE tenant_id=:t "
                                "AND object_type='episode' "
                                "AND object_id IN :ids"
                            ).bindparams(bindparam("ids", expanding=True)),
                            {"t": tenant_id, "ids": episode_ids},
                        )
                        await session.execute(
                            delete(EpisodeRow).where(
                                EpisodeRow.tenant_id == tenant_id,
                                EpisodeRow.episode_id.in_(episode_ids),
                            )
                        )
                        count += len(episode_ids)
            for model in (SocialNameRow, SocialDeliveryRow, SocialRelationshipRow):
                if predicates and set(predicates) == {"nickname"} and model is not SocialNameRow:
                    continue
                conditions = (
                    model.tenant_id == tenant_id,
                    model.channel_type == identity[0],
                    model.channel_instance_id == identity[1],
                    model.user_id == identity[2],
                )
                if model in (SocialNameRow, SocialDeliveryRow):
                    ids = (
                        await session.scalars(select(model.source_message_id).where(*conditions))
                    ).all()
                    for source_id in ids:
                        await session.execute(
                            pg_insert(EpisodeSourceBlockRow)
                            .values(
                                message_id=source_id, tenant_id=tenant_id, reason_code="forgotten"
                            )
                            .on_conflict_do_update(
                                index_elements=[EpisodeSourceBlockRow.message_id],
                                set_={"reason_code": "forgotten"},
                            )
                        )
                result = await session.execute(
                    delete(model).where(*conditions).returning(model.tenant_id)
                )
                count += len(result.all())
            if not predicates or set(predicates) & {"social", "relationship"}:
                result = await session.execute(
                    delete(AgentReflectionRow)
                    .where(
                        AgentReflectionRow.subject_id == identity[2],
                        AgentReflectionRow.conversation_id.in_(scope_conversations),
                    )
                    .returning(AgentReflectionRow.reflection_id)
                )
                count += len(result.all())
            await session.commit()
            return count
