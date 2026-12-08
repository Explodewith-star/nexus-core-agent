"""Explicit, account-bound role relationships in the Agent's persona."""

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from nexus.modules.conversation.domain.social import SocialScope

PRIVATE_ACCEPT = "/relation accept"
PRIVATE_WITHDRAW = "/relation withdraw"
_BINDING_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


def is_role_consent(text: str) -> bool:
    command = text.strip()
    return command in {PRIVATE_ACCEPT, PRIVATE_WITHDRAW} or command.startswith(PRIVATE_ACCEPT + " ")


def consent_binding_id(command: str) -> str | None:
    candidate = command.removeprefix(PRIVATE_ACCEPT + " ")
    return candidate if _BINDING_ID.fullmatch(candidate) else None


class PersonaRole(StrEnum):
    MOTHER = "mother"
    OLDER_BROTHER = "older_brother"


class RoleVariant(StrEnum):
    UNSPECIFIED = "unspecified"
    FAMILY = "family"
    ONLINE = "online"


@dataclass(frozen=True, kw_only=True)
class RoleUse:
    grant_id: str
    role: PersonaRole
    variant: RoleVariant

    @property
    def source_ref(self) -> str:
        return f"persona_role:{self.grant_id}"

    def context(self) -> str:
        if self.role is PersonaRole.MOTHER:
            description = "妈妈"
        elif self.variant is RoleVariant.FAMILY:
            description = "亲哥哥"
        elif self.variant is RoleVariant.ONLINE:
            description = "在网上认识、以哥哥相称的人"
        else:
            description = "哥哥（具体属于哪一种哥哥尚未确定）"
        return (
            f"本轮回复对象在大肥鱼的角色设定中是{description}。"
            "关系可用于理解对话；称呼仍以对方本场合允许的称呼为准。"
            "回答关系时明确属于角色设定，勿推断现实亲属关系、共同经历或权限。"
        )


class RoleRelationshipReader(Protocol):
    async def for_message(self, scope: SocialScope, message_id: str) -> RoleUse | None: ...


class RoleConsentWriter(Protocol):
    async def set_private_consent(
        self,
        scope: SocialScope,
        message_id: str,
        *,
        allow: bool,
        expected_binding_id: str | None = None,
    ) -> bool: ...
