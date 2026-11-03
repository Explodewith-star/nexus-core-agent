"""Local break-glass utility for access policy administration."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from nexus.modules.access.application.policy_file import parse_policy_document
from nexus.modules.access.application.ports import PolicyGrant
from nexus.modules.access.application.service import AccessService
from nexus.modules.access.domain.scope import ChatKind, GrantEffect
from nexus.modules.access.infrastructure.uow import SqlAccessUnitOfWork
from nexus.modules.identity.api import derive_identity_id
from nexus.shared.infra.clock import SystemClock
from nexus.shared.infra.config import Settings, get_settings
from nexus.shared.infra.db import create_engine, create_session_factory


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage Nexus access policy directly in PostgreSQL."
    )
    subparsers = parser.add_subparsers(dest="action", required=True)

    subparsers.add_parser("scope", help="show current allow/deny policy")

    for action in ("allow", "deny"):
        command = subparsers.add_parser(action, help=f"add a chat to {action}")
        command.add_argument("chat_id")
        command.add_argument("--kind", choices=[item.value for item in ChatKind])
        command.add_argument("--name", default="")

    for action in ("allow-remove", "deny-remove"):
        command = subparsers.add_parser(action, help=f"remove a chat from {action.split('-')[0]}")
        command.add_argument("chat_id")

    for action in ("operator-add", "operator-remove"):
        command = subparsers.add_parser(action, help=f"grant/revoke {action.split('-')[1]} role")
        command.add_argument("wxid")

    export_parser = subparsers.add_parser("export", help="export current policy as JSON")
    export_parser.add_argument("path", type=Path)

    import_parser = subparsers.add_parser("import", help="validate or replace policy from JSON")
    import_parser.add_argument("path", type=Path)
    import_parser.add_argument(
        "--apply",
        action="store_true",
        help="apply the validated policy; without this flag the command is a dry run",
    )
    return parser


def _kind(chat_id: str, explicit: str | None) -> ChatKind:
    if explicit:
        return ChatKind(explicit)
    return ChatKind.GROUP if chat_id.endswith("@chatroom") else ChatKind.DIRECT


def _parse_policy_file(
    path: Path, *, tenant_id: str, channel_instance_id: str
) -> tuple[bool, tuple[PolicyGrant, ...]]:
    try:
        payload: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读取策略文件：{exc}") from exc
    return parse_policy_document(
        payload,
        tenant_id=tenant_id,
        channel_instance_id=channel_instance_id,
    )


async def _run(args: argparse.Namespace, settings: Settings) -> int:
    owner = settings.owner_channel_user_id
    if not owner:
        raise ValueError("先在 .env 设置 NEXUS_OWNER_CHANNEL_USER_ID")
    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    access = AccessService(
        lambda: SqlAccessUnitOfWork(session_factory),
        clock=SystemClock(),
        owner_channel_user_id=owner,
        agent_channel_user_id=settings.agent_channel_user_id,
        legacy_whitelist=settings.legacy_channel_whitelist,
    )
    scope = {
        "tenant_id": settings.channel_tenant_id,
        "channel_instance_id": settings.channel_instance_id,
    }
    actor_identity_id = derive_identity_id(
        tenant_id=settings.channel_tenant_id,
        channel_instance_id=settings.channel_instance_id,
        channel_user_id=owner,
    )
    try:
        await access.bootstrap(**scope)
        if args.action == "scope":
            policy = await access.policy(**scope)
            print(
                json.dumps(
                    {
                        "allowlist_enabled": not policy.empty_means_all,
                        "allow": list(policy.allow),
                        "deny": list(policy.deny),
                        "version": policy.version,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif args.action in {"allow", "deny"}:
            await access.grant_chat(
                **scope,
                actor_channel_user_id=owner,
                actor_identity_id=actor_identity_id,
                chat_id=args.chat_id,
                kind=_kind(args.chat_id, args.kind),
                effect=GrantEffect.ALLOW if args.action == "allow" else GrantEffect.DENY,
                display_name=args.name or None,
                source="cli",
                actor_type="console_user",
            )
            print(f"{args.action}: {args.chat_id}")
        elif args.action in {"allow-remove", "deny-remove"}:
            effect = GrantEffect.ALLOW if args.action == "allow-remove" else GrantEffect.DENY
            result = await access.revoke_chat(
                **scope,
                actor_channel_user_id=owner,
                actor_identity_id=actor_identity_id,
                chat_id=args.chat_id,
                expected_effect=effect,
                actor_type="console_user",
            )
            print(f"{result}: {args.chat_id}")
        elif args.action == "operator-add":
            result = await access.grant_operator(
                tenant_id=settings.channel_tenant_id,
                channel_instance_id=settings.channel_instance_id,
                actor_channel_user_id=owner,
                actor_identity_id=actor_identity_id,
                target_channel_user_id=args.wxid,
                source="cli",
                actor_type="console_user",
            )
            print(f"{result}: {args.wxid}")
        elif args.action == "operator-remove":
            result = await access.revoke_operator(
                tenant_id=settings.channel_tenant_id,
                channel_instance_id=settings.channel_instance_id,
                actor_channel_user_id=owner,
                actor_identity_id=actor_identity_id,
                target_channel_user_id=args.wxid,
                actor_type="console_user",
            )
            print(f"{result}: {args.wxid}")
        elif args.action == "export":
            payload = await access.export_policy_for_cli(
                **scope,
                actor_channel_user_id=owner,
                actor_identity_id=actor_identity_id,
            )
            args.path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(f"已导出到 {args.path}")
        elif args.action == "import":
            allowlist_enabled, grants = _parse_policy_file(
                args.path,
                tenant_id=settings.channel_tenant_id,
                channel_instance_id=settings.channel_instance_id,
            )
            if not args.apply:
                print(
                    f"校验通过：{len(grants)} 项，allowlist_enabled={allowlist_enabled}；"
                    "加 --apply 才会写库。"
                )
            else:
                count = await access.replace_policy_from_cli(
                    **scope,
                    actor_channel_user_id=owner,
                    actor_identity_id=actor_identity_id,
                    grants=grants,
                    allowlist_enabled=allowlist_enabled,
                )
                print(f"已导入 {count} 项访问策略。")
        return 0
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args, get_settings()))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
