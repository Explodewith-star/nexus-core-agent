"""Validate versioned access-policy import documents."""

from __future__ import annotations

from nexus.modules.access.application.ports import PolicyGrant
from nexus.modules.access.domain.scope import ChatGrant, ChatKind, GrantEffect


def parse_policy_document(
    payload: object, *, tenant_id: str, channel_instance_id: str
) -> tuple[bool, tuple[PolicyGrant, ...]]:
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError("策略文件必须是 schema_version=1 的 JSON 对象")
    if payload.get("tenant_id") != tenant_id:
        raise ValueError("策略文件 tenant_id 与当前配置不一致")
    if payload.get("channel_instance_id") != channel_instance_id:
        raise ValueError("策略文件 channel_instance_id 与当前配置不一致")
    allowlist_enabled = payload.get("allowlist_enabled")
    entries = payload.get("grants")
    if not isinstance(allowlist_enabled, bool) or not isinstance(entries, list):
        raise ValueError("策略文件缺少 allowlist_enabled 或 grants")
    grants: list[PolicyGrant] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("grants 中的每项都必须是 JSON 对象")
        chat_id = entry.get("chat_id")
        if not isinstance(chat_id, str) or not chat_id.strip() or chat_id != chat_id.strip():
            raise ValueError("chat_id 必须是非空且无首尾空白的字符串")
        if chat_id in seen:
            raise ValueError(f"chat_id 重复：{chat_id}")
        seen.add(chat_id)
        try:
            kind = ChatKind(str(entry.get("kind")))
            effect = GrantEffect(str(entry.get("effect")))
        except ValueError as exc:
            raise ValueError(f"chat_id 的 kind/effect 非法：{chat_id}") from exc
        display_name = entry.get("display_name")
        if display_name is not None and not isinstance(display_name, str):
            raise ValueError(f"display_name 必须是字符串或 null：{chat_id}")
        grants.append(
            PolicyGrant(
                grant=ChatGrant(chat_id=chat_id, kind=kind, effect=effect),
                display_name=display_name,
            )
        )
    if not allowlist_enabled and any(item.grant.effect is GrantEffect.ALLOW for item in grants):
        raise ValueError("allowlist_enabled=false 时不能包含 allow grant")
    return allowlist_enabled, tuple(grants)


__all__ = ["parse_policy_document"]
