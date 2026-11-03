from __future__ import annotations

from nexus.modules.access.domain.command import AdminAction, parameter_hash
from nexus.modules.access.domain.roles import Capability, Role, capability_matrix, decide
from nexus.modules.access.domain.scope import ChatGrant, ChatKind, EffectiveScope, GrantEffect


def test_capability_matrix_keeps_creator_only_capabilities() -> None:
    assert decide(Role.CREATOR, Capability.ROLE_GRANT)
    assert not decide(Role.OPERATOR, Capability.ROLE_GRANT)
    assert not decide(Role.MEMBER, Capability.CHAT_SCOPE_READ)
    assert not decide(Role.CREATOR, Capability.ROLE_BIND_CREATOR)
    assert len(capability_matrix()) == 3


def test_scope_deny_precedes_allow() -> None:
    grants = (
        ChatGrant(chat_id="wxid_a", kind=ChatKind.DIRECT, effect=GrantEffect.ALLOW),
        ChatGrant(chat_id="wxid_a", kind=ChatKind.DIRECT, effect=GrantEffect.DENY),
    )

    assert not EffectiveScope.evaluate(chat_id="wxid_a", grants=grants)


def test_empty_allow_list_means_all_except_denied_chats() -> None:
    grants = (ChatGrant(chat_id="wxid_blocked", kind=ChatKind.DIRECT, effect=GrantEffect.DENY),)

    assert EffectiveScope.evaluate(chat_id="wxid_other", grants=grants)
    assert not EffectiveScope.evaluate(chat_id="wxid_blocked", grants=grants)


def test_nonempty_allow_list_denies_unlisted_chats() -> None:
    grants = (ChatGrant(chat_id="wxid_allowed", kind=ChatKind.DIRECT, effect=GrantEffect.ALLOW),)

    assert EffectiveScope.evaluate(chat_id="wxid_allowed", grants=grants)
    assert not EffectiveScope.evaluate(chat_id="wxid_other", grants=grants)


def test_allowlist_mode_is_explicit_when_creator_is_implicit() -> None:
    assert not EffectiveScope.evaluate(
        chat_id="wxid_other",
        grants=(),
        allowlist_enabled=True,
    )
    assert EffectiveScope.evaluate(
        chat_id="wxid_other",
        grants=(),
        allowlist_enabled=False,
    )


def test_parameter_hash_binds_action_and_target() -> None:
    allow = parameter_hash(
        action=AdminAction.ALLOW_ADD,
        target_chat_id="wxid_a",
        target_kind=ChatKind.DIRECT,
    )
    same = parameter_hash(
        action=AdminAction.ALLOW_ADD,
        target_chat_id="wxid_a",
        target_kind=ChatKind.DIRECT,
    )
    deny = parameter_hash(
        action=AdminAction.DENY_ADD,
        target_chat_id="wxid_a",
        target_kind=ChatKind.DIRECT,
    )

    assert allow == same
    assert allow != deny
