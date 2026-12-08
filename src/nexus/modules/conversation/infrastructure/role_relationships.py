"""PostgreSQL storage for explicit, versioned persona relationships."""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.application.role_relationships import (
    PersonaRole,
    RoleUse,
    RoleVariant,
)
from nexus.modules.conversation.domain.social import SocialScope
from nexus.modules.conversation.infrastructure.models import (
    ConversationRow,
    InboundEventRow,
    MessageRow,
    PersonaRoleBindingRow,
    PersonaRoleGrantRow,
)


def _bindings(scope: SocialScope) -> Select[PersonaRoleBindingRow]:
    return select(PersonaRoleBindingRow).where(
        PersonaRoleBindingRow.tenant_id == scope.tenant_id,
        PersonaRoleBindingRow.channel_type == scope.channel_type,
        PersonaRoleBindingRow.channel_instance_id == scope.channel_instance_id,
        PersonaRoleBindingRow.agent_id == scope.agent_id,
        PersonaRoleBindingRow.revoked_at.is_(None),
    )


def _private_source(scope: SocialScope, message_id: str) -> Select[datetime]:
    return (
        select(MessageRow.occurred_at)
        .join(ConversationRow, ConversationRow.conversation_id == MessageRow.conversation_id)
        .where(
            ConversationRow.tenant_id == scope.tenant_id,
            ConversationRow.channel_type == scope.channel_type,
            ConversationRow.channel_instance_id == scope.channel_instance_id,
            ConversationRow.conversation_id == scope.conversation_id,
            ConversationRow.kind == "direct",
            MessageRow.message_id == message_id,
            MessageRow.sender_channel_user_id == scope.user_id,
            select(InboundEventRow.event_id)
            .where(
                InboundEventRow.tenant_id == scope.tenant_id,
                InboundEventRow.channel_type == scope.channel_type,
                InboundEventRow.channel_instance_id == scope.channel_instance_id,
                InboundEventRow.conversation_id == scope.conversation_id,
                InboundEventRow.message_id == message_id,
                InboundEventRow.event_type == "message.created",
            )
            .exists(),
        )
    )


def _is_private_peer(scope: SocialScope) -> bool:
    # WeChat's direct conversation ID and its other participant share the same account ID.
    return (
        scope.channel_type == "wechat_desktop"
        and scope.direct
        and scope.user_id == scope.conversation_id
        and scope.user_id != scope.agent_id
    )


class SqlRoleRelationships:
    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self._factory = factory

    async def for_message(self, scope: SocialScope, message_id: str) -> RoleUse | None:
        if not _is_private_peer(scope):
            return None
        async with self._factory() as session:
            return await self.read(session, scope, message_id)

    @staticmethod
    async def read(session: AsyncSession, scope: SocialScope, message_id: str) -> RoleUse | None:
        if not _is_private_peer(scope):
            return None
        source_at = await session.scalar(_private_source(scope, message_id))
        if source_at is None:
            return None
        row = (
            await session.execute(
                _bindings(scope)
                .with_only_columns(
                    PersonaRoleBindingRow.role,
                    PersonaRoleBindingRow.variant,
                    PersonaRoleGrantRow.grant_id,
                )
                .join(
                    PersonaRoleGrantRow,
                    PersonaRoleGrantRow.binding_id == PersonaRoleBindingRow.binding_id,
                )
                .where(
                    PersonaRoleBindingRow.subject_id == scope.user_id,
                    PersonaRoleGrantRow.conversation_id == scope.conversation_id,
                    PersonaRoleGrantRow.revoked_at.is_(None),
                    PersonaRoleGrantRow.granted_at <= source_at,
                )
            )
        ).one_or_none()
        if row is None:
            return None
        return RoleUse(
            role=PersonaRole(row.role), variant=RoleVariant(row.variant), grant_id=row.grant_id
        )

    async def current(self, scope: SocialScope) -> tuple[PersonaRoleBindingRow, ...]:
        async with self._factory() as session:
            return tuple((await session.scalars(_bindings(scope))).all())

    async def bind(
        self,
        scope: SocialScope,
        role: PersonaRole,
        variant: RoleVariant,
        *,
        actor: str,
        at: datetime,
        expected_binding_id: str | None,
        allow_self: bool,
    ) -> str:
        if not _is_private_peer(scope) or (allow_self and actor != scope.user_id):
            raise ValueError("角色绑定和本人许可需要核对实际账号")
        async with self._factory.begin() as session:
            current = await self._current_binding(session, scope, role)
            if (current.binding_id if current else None) != expected_binding_id:
                raise ValueError("绑定版本已变化，请重新预览")
            if current and (current.subject_id, current.role, current.variant) == (
                scope.user_id,
                role.value,
                variant.value,
            ):
                binding = current
            else:
                if current:
                    await self._revoke(session, current, at)
                binding = PersonaRoleBindingRow(
                    binding_id=str(uuid4()),
                    tenant_id=scope.tenant_id,
                    channel_type=scope.channel_type,
                    channel_instance_id=scope.channel_instance_id,
                    agent_id=scope.agent_id,
                    subject_id=scope.user_id,
                    role=role.value,
                    variant=variant.value,
                    bound_by=actor,
                    bound_at=at,
                )
                session.add(binding)
                await session.flush()
            if allow_self and not await self._used_grant(session, f"creator:{binding.binding_id}"):
                await self._set_grant(
                    session, binding, scope, at, f"creator:{binding.binding_id}", allow=True
                )
            return binding.binding_id

    async def unbind(self, scope: SocialScope, binding_id: str, *, at: datetime) -> bool:
        async with self._factory.begin() as session:
            binding = await session.scalar(
                _bindings(scope)
                .where(PersonaRoleBindingRow.binding_id == binding_id)
                .with_for_update()
            )
            if binding is None:
                return False
            await self._revoke(session, binding, at)
            return True

    async def set_private_consent(
        self,
        scope: SocialScope,
        message_id: str,
        *,
        allow: bool,
        expected_binding_id: str | None = None,
    ) -> bool:
        if not _is_private_peer(scope):
            return False
        async with self._factory.begin() as session:
            source_at = await session.scalar(_private_source(scope, message_id))
            binding = await session.scalar(
                _bindings(scope)
                .where(PersonaRoleBindingRow.subject_id == scope.user_id)
                .with_for_update()
            )
            if source_at is None or binding is None or source_at < binding.bound_at:
                return False
            if allow and binding.binding_id != expected_binding_id:
                return False
            return await self._set_grant(
                session, binding, scope, source_at, message_id, allow=allow
            )

    async def _set_grant(
        self,
        session: AsyncSession,
        binding: PersonaRoleBindingRow,
        scope: SocialScope,
        at: datetime,
        source_id: str,
        *,
        allow: bool,
    ) -> bool:
        if await self._used_grant(session, source_id):
            return False
        latest = await session.scalar(
            select(PersonaRoleGrantRow)
            .where(
                PersonaRoleGrantRow.binding_id == binding.binding_id,
                PersonaRoleGrantRow.conversation_id == scope.conversation_id,
            )
            .order_by(PersonaRoleGrantRow.granted_at.desc())
            .limit(1)
        )
        if latest:
            cutoff = latest.revoked_at or latest.granted_at
            if at < cutoff or (at == cutoff and (allow or latest.revoked_at is not None)):
                return False
        if latest and latest.revoked_at is None:
            latest.revoked_at = at
            await session.flush()
        # A withdrawn consent is also an ordering fence, even if no grant was active.
        session.add(
            PersonaRoleGrantRow(
                grant_id=str(uuid4()),
                binding_id=binding.binding_id,
                conversation_id=scope.conversation_id,
                granted_at=at,
                source_id=source_id,
                revoked_at=None if allow else at,
            )
        )
        return True

    @staticmethod
    async def _used_grant(session: AsyncSession, source_id: str) -> bool:
        return bool(
            await session.scalar(
                select(PersonaRoleGrantRow.grant_id).where(
                    PersonaRoleGrantRow.source_id == source_id
                )
            )
        )

    @staticmethod
    async def _current_binding(
        session: AsyncSession, scope: SocialScope, role: PersonaRole
    ) -> PersonaRoleBindingRow | None:
        target = (
            PersonaRoleBindingRow.role == PersonaRole.MOTHER.value
            if role is PersonaRole.MOTHER
            else PersonaRoleBindingRow.subject_id == scope.user_id
        )
        return await session.scalar(_bindings(scope).where(target).with_for_update())

    @staticmethod
    async def _revoke(session: AsyncSession, binding: PersonaRoleBindingRow, at: datetime) -> None:
        binding.revoked_at = at
        await session.execute(
            update(PersonaRoleGrantRow)
            .where(
                PersonaRoleGrantRow.binding_id == binding.binding_id,
                PersonaRoleGrantRow.revoked_at.is_(None),
            )
            .values(revoked_at=at)
        )
