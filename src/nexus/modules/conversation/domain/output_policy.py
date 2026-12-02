"""输出策略门（Output Policy Gate）。

对应《开发设计思路》2.2「原始证据约束派生知识」与 2.4「读取权限与披露权限分离」。

三条规则，按顺序执行：

1. **敏感性越界**：内容的敏感等级高于当前披露范围允许的上限 → 一律 block；
2. **存在无证据陈述**（``unsupported``）→ block，要求重新生成。
   宁可不说，也不能说没有依据的话；
3. **存在部分证据陈述**（``partially_supported``）且当前不允许 → redact，
   由调用方删掉这些陈述（或重新生成）后再发。

不变量：标称 ``supported`` / ``partially_supported`` 的陈述**必须带证据引用**，
否则在构造期就抛错——这类错误不应该留到运行时才发现。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.domain.sensitivity import Sensitivity

_GAME_ACTIVITY = r"(?:开黑|联机|[打玩]游戏|打[一两几]把|双排|组排|排位|上分)"
_GAME_TIME = r"(?:现在|今晚|明晚|下次|等会儿?|一会儿?|待会儿?|晚点|马上)"
_GAME_PARTICIPATION = re.compile(
    rf"(?:想|要|准备)?{_GAME_ACTIVITY}(?:的话|了|时)?(?:就)?(?:喊|叫|带|拉|捎)上?我"
    rf"(?=$|[啊吧呀呗嘛哦])"
    rf"|^{_GAME_TIME}?来(?:一起)?(?:开黑|联机|双排|组排)(?=$|[啊吧呀呗嘛哦])"
    rf"|^(?:咱们|我们)(?:俩)?{_GAME_TIME}?一起{_GAME_ACTIVITY}"
    rf"|^{_GAME_TIME}?(?:我|咱俩)(?:{_GAME_TIME}|已经|刚刚?|昨天|昨晚|"
    rf"可以|要|会|也|经常|平时|习惯|想)*(?:跟你们?|和你们?)?(?:一起)?"
    rf"(?:{_GAME_ACTIVITY}|上号|登录游戏|进(?:游戏|房间|队伍)|玩过|玩了|赢了[一两几]把)"
    r"|^(?:等|带|拉|叫|喊|加|算)上?我(?:上号|进队|进房|进游戏|一起玩|一个)"
    r"|^(?:等我|这就|马上|一会儿?|待会儿?)上号"
    r"|^我上[了过]号"
)
_GAME_INVITATION = re.compile(rf"(?:一起|来|要不要|跟我|和我){_GAME_TIME}?{_GAME_ACTIVITY}")
_ACCEPT_GAME_INVITATION = re.compile(r"(?:好|行|可以|没问题|来|走|等我)[啊呀吧哇的 ]*[。！!~～]*")


def claims_game_participation(text: str, *, replying_to: str | None) -> bool:
    """Catch actionable first-person invitations and claims in generated chat."""
    if (
        replying_to
        and _GAME_INVITATION.search(replying_to)
        and _ACCEPT_GAME_INVITATION.fullmatch(text.strip())
    ):
        return True
    clauses = re.split(r"[。！？!?；;，,、\n]+", re.sub(r"[^\S\n]+", "", text))
    return any(_GAME_PARTICIPATION.search(clause) for clause in clauses)


class DisclosureScope(StrEnum):
    CURRENT_CONVERSATION = "current_conversation"
    CURRENT_WORKSPACE = "current_workspace"
    TENANT_PUBLIC = "tenant_public"


class ClaimVerification(StrEnum):
    SUPPORTED = "supported"
    PARTIALLY_SUPPORTED = "partially_supported"
    UNSUPPORTED = "unsupported"
    NOT_REQUIRED = "not_required"


class DisclosureDecision(StrEnum):
    ALLOW = "allow"
    REDACT = "redact"
    BLOCK = "block"


_NON_NEGOTIABLE: dict[DisclosureScope, Sensitivity] = {
    DisclosureScope.CURRENT_CONVERSATION: Sensitivity.PRIVATE,
    DisclosureScope.CURRENT_WORKSPACE: Sensitivity.INTERNAL,
    DisclosureScope.TENANT_PUBLIC: Sensitivity.PUBLIC,
}


@dataclass(frozen=True, kw_only=True)
class Claim(ValueObject):
    """回复中的一条可核查陈述。"""

    claim_id: str
    text: str
    verification: ClaimVerification
    evidence_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.claim_id:
            raise InvalidValueError("claim_id 不能为空")
        needs_evidence = self.verification in {
            ClaimVerification.SUPPORTED,
            ClaimVerification.PARTIALLY_SUPPORTED,
        }
        if needs_evidence and not self.evidence_refs:
            raise InvalidValueError(
                "标称为有证据的陈述必须携带 evidence_refs",
                claim_id=self.claim_id,
                verification=self.verification.value,
            )


@dataclass(frozen=True, kw_only=True)
class OutputPolicyDecision:
    allowed: bool
    decision: DisclosureDecision
    reasons: tuple[str, ...] = ()
    redacted_claim_ids: tuple[str, ...] = ()
    blocked_claim_ids: tuple[str, ...] = ()


class OutputPolicy:
    """无状态策略对象。"""

    def __init__(
        self,
        *,
        scope_limits: Mapping[DisclosureScope, Sensitivity] | None = None,
        allow_partially_supported: bool = False,
    ) -> None:
        self._limits = dict(_NON_NEGOTIABLE if scope_limits is None else scope_limits)
        self._allow_partial = allow_partially_supported

    def evaluate(
        self,
        *,
        claims: tuple[Claim, ...],
        scope: DisclosureScope,
        sensitivity: Sensitivity,
    ) -> OutputPolicyDecision:
        limit = self._limits.get(scope, Sensitivity.PUBLIC)

        if sensitivity.exceeds(limit):
            return OutputPolicyDecision(
                allowed=False,
                decision=DisclosureDecision.BLOCK,
                reasons=(f"sensitivity_exceeds_scope:{sensitivity.value}>{limit.value}",),
            )

        unsupported = tuple(
            claim.claim_id
            for claim in claims
            if claim.verification is ClaimVerification.UNSUPPORTED
        )
        if unsupported:
            return OutputPolicyDecision(
                allowed=False,
                decision=DisclosureDecision.BLOCK,
                reasons=("unsupported_claims",),
                blocked_claim_ids=unsupported,
            )

        partial = tuple(
            claim.claim_id
            for claim in claims
            if claim.verification is ClaimVerification.PARTIALLY_SUPPORTED
        )
        if partial and not self._allow_partial:
            return OutputPolicyDecision(
                allowed=False,
                decision=DisclosureDecision.REDACT,
                reasons=("partially_supported_claims",),
                redacted_claim_ids=partial,
            )

        return OutputPolicyDecision(
            allowed=True,
            decision=DisclosureDecision.ALLOW,
        )
