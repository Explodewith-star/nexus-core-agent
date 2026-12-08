"""Manage confirmed, account-bound persona roles from the platform host."""

import argparse
import asyncio
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from nexus.bootstrap.access import ChannelContactTargetResolver, SqlChatTargetResolver
from nexus.modules.access.api import ChatKind
from nexus.modules.access.application.admin_commands import TargetLookupUnavailableError
from nexus.modules.conversation.application.role_relationships import (
    PersonaRole,
    RoleVariant,
)
from nexus.modules.conversation.domain.social import SocialScope
from nexus.modules.conversation.infrastructure.role_relationships import SqlRoleRelationships
from nexus.shared.infra.config import Settings, get_settings
from nexus.shared.infra.db import create_engine, create_session_factory


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    bind = commands.add_parser("bind")
    bind.add_argument("role", type=PersonaRole, choices=list(PersonaRole))
    bind.add_argument("target", help="Exact WeChat ID, observed wxid, or @creator")
    bind.add_argument(
        "--variant", type=RoleVariant, choices=list(RoleVariant), default=RoleVariant.UNSPECIFIED
    )
    bind.add_argument(
        "--allow-self", action="store_true", help="Confirm the creator's own private consent"
    )
    bind.add_argument("--confirm", help="Confirmation code from an identical preview")
    unbind = commands.add_parser("unbind")
    unbind.add_argument("binding_id")
    unbind.add_argument("--confirm", help="Confirmation code from an identical preview")
    return parser


def _scope(settings: Settings, user_id: str) -> SocialScope:
    return SocialScope(
        tenant_id=settings.channel_tenant_id,
        channel_type="wechat_desktop",
        channel_instance_id=settings.channel_instance_id,
        agent_id=settings.agent_channel_user_id,
        user_id=user_id,
        conversation_id=user_id,
        direct=True,
    )


async def _target(
    target_text: str, settings: Settings, platform_targets: SqlChatTargetResolver
) -> str:
    if target_text == "@creator":
        return settings.owner_channel_user_id
    contact_scope = dict(
        tenant_id=settings.channel_tenant_id,
        channel_instance_id=settings.channel_instance_id,
        name=target_text,
    )
    try:
        contacts = await ChannelContactTargetResolver(
            token=settings.internal_api_token
        ).find_by_name(**contact_scope)
    except TargetLookupUnavailableError:
        contacts = ()
    if not contacts:
        contacts = tuple(
            target
            for target in await platform_targets.find_by_name(**contact_scope)
            if target.chat_id == target_text
        )
    if (
        not contacts
        and target_text.startswith("wxid_")
        and await platform_targets.has_direct_identity(
            tenant_id=settings.channel_tenant_id,
            channel_instance_id=settings.channel_instance_id,
            channel_user_id=target_text,
        )
    ):
        return target_text
    if len(contacts) != 1 or contacts[0].kind is not ChatKind.DIRECT:
        raise ValueError("需要唯一可信的微信账号。请检查联系人服务或提供已观察的 wxid")
    return contacts[0].chat_id


def _confirm(provided: str | None, *coordinates: str | bool | None) -> bool:
    payload = json.dumps(coordinates, ensure_ascii=False).encode()
    code = hashlib.sha256(payload).hexdigest()[:16]
    if provided is None:
        print(f"Preview only. Repeat the command with --confirm {code}")
        return False
    if provided != code:
        raise ValueError("确认码不匹配，请重新预览")
    return True


async def _manage(args: argparse.Namespace, settings: Settings) -> int:
    if not (
        settings.owner_channel_user_id
        and settings.agent_channel_user_id
        and settings.internal_api_token
    ):
        raise ValueError("需要已配置创造者、Agent 微信账号和内部令牌")
    engine = create_engine(settings.database_url)
    factory = create_session_factory(engine)
    store = SqlRoleRelationships(factory)
    scope = _scope(settings, settings.owner_channel_user_id)
    try:
        active = await store.current(scope)
        if args.command == "list":
            for binding in active:
                print(
                    f"{binding.binding_id} {binding.role} {binding.variant} "
                    f"...{binding.subject_id[-4:]}"
                )
            return 0
        if args.command == "unbind":
            binding = next((item for item in active if item.binding_id == args.binding_id), None)
            if binding is None:
                raise ValueError("当前实例没有这条有效绑定")
            if _confirm(args.confirm, "unbind", scope.agent_id, binding.binding_id):
                if not await store.unbind(scope, binding.binding_id, at=datetime.now(UTC)):
                    raise ValueError("绑定已变化，请重新预览")
                print("Binding revoked.")
            return 0

        target = await _target(args.target, settings, SqlChatTargetResolver(factory))
        if target in {"", scope.agent_id, "unknown"} or target.endswith("@chatroom"):
            raise ValueError("不能向自身、群或未知账号绑定角色")
        if args.allow_self and target != settings.owner_channel_user_id:
            raise ValueError("只有创造者本人可在此确认自己的私聊许可")
        if args.role is PersonaRole.MOTHER and args.variant is not RoleVariant.UNSPECIFIED:
            raise ValueError("妈妈角色目前只使用 unspecified")
        current = next(
            (
                item
                for item in active
                if (
                    item.role == PersonaRole.MOTHER
                    if args.role is PersonaRole.MOTHER
                    else item.subject_id == target
                )
            ),
            None,
        )
        current_id = current.binding_id if current else None
        print(f"Bind {args.role} ({args.variant}) to ...{target[-4:]}")
        print(f"Private self-consent: {args.allow_self}")
        if current_id:
            print(f"Current binding: {current_id}")
        if _confirm(
            args.confirm,
            scope.tenant_id,
            scope.channel_instance_id,
            scope.agent_id,
            args.role,
            args.variant,
            target,
            current_id,
            args.allow_self,
        ):
            binding_id = await store.bind(
                _scope(settings, target),
                args.role,
                args.variant,
                actor=settings.owner_channel_user_id,
                at=datetime.now(UTC),
                expected_binding_id=current_id,
                allow_self=args.allow_self,
            )
            print(f"Binding stored: {binding_id}")
        return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(_manage(_parser().parse_args(), get_settings())))
    except (ValueError, SQLAlchemyError) as exc:
        print(str(exc) if isinstance(exc, ValueError) else type(exc).__name__, file=sys.stderr)
        sys.exit(2)
