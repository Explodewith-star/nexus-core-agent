from __future__ import annotations

from pathlib import Path

import pytest

from nexus.modules.access.application.policy_file import parse_policy_document
from nexus.modules.access.domain.scope import ChatKind, GrantEffect


def _write_policy(
    tmp_path: Path,
    *,
    allowlist_enabled: bool = True,
    grants: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    payload = {
        "schema_version": 1,
        "tenant_id": "t1",
        "channel_instance_id": "wx-1",
        "allowlist_enabled": allowlist_enabled,
        "grants": grants
        if grants is not None
        else [
            {
                "chat_id": "wxid_friend",
                "kind": "direct",
                "effect": "allow",
                "display_name": "朋友",
            }
        ],
    }
    return payload


def test_policy_import_parser_preserves_display_name_and_mode(tmp_path: Path) -> None:
    payload = _write_policy(tmp_path)
    allowlist_enabled, grants = parse_policy_document(
        payload, tenant_id="t1", channel_instance_id="wx-1"
    )

    assert allowlist_enabled is True
    assert len(grants) == 1
    assert grants[0].grant.chat_id == "wxid_friend"
    assert grants[0].grant.kind is ChatKind.DIRECT
    assert grants[0].grant.effect is GrantEffect.ALLOW
    assert grants[0].display_name == "朋友"


def test_policy_import_rejects_duplicate_chat_ids(tmp_path: Path) -> None:
    entry = {"chat_id": "wxid_friend", "kind": "direct", "effect": "allow"}

    with pytest.raises(ValueError, match="重复"):
        parse_policy_document(
            _write_policy(tmp_path, grants=[entry, entry]),
            tenant_id="t1",
            channel_instance_id="wx-1",
        )


def test_policy_import_requires_explicit_allowlist_mode(tmp_path: Path) -> None:
    payload = _write_policy(
        tmp_path,
        allowlist_enabled=False,
        grants=[{"chat_id": "wxid_friend", "kind": "direct", "effect": "allow"}],
    )

    with pytest.raises(ValueError, match="allowlist_enabled"):
        parse_policy_document(payload, tenant_id="t1", channel_instance_id="wx-1")


def test_policy_file_is_bound_to_current_instance(tmp_path: Path) -> None:
    payload = _write_policy(tmp_path)

    with pytest.raises(ValueError, match="channel_instance_id"):
        parse_policy_document(payload, tenant_id="t1", channel_instance_id="wx-2")
