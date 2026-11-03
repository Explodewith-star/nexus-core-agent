"""证据引用核验。

`OutputPolicy` 只能看到 ``Claim.verification``——一个由调用方填的枚举。
它无法区分"模型真的查过"和"模型声称查过"。本模块补上这一环：
在门禁之前把每条引用拿去库里核验，验不过的降级成 ``UNSUPPORTED``，
让门禁按既有规则拦下。

为什么降级而不是报错：
* 不可信的 claim 是**运行期的正常情况**（模型会编、上游会脏），
  不是调用方的编程错误；用 400 会把"内容不该发"和"请求写错了"
  混成同一件事；
* 降级后走的是同一条门禁路径，规则只有一处，不会出现两套判定；
* 降级原因会进审计和响应，调用方仍能看出是哪条证据没通过。

为什么放在应用层而不是领域层：
``OutputPolicy`` 是纯函数（可重放、可比较），查库会破坏这个性质。
因此核验在用例层完成，领域层继续只认已验证的事实。
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from nexus.modules.conversation.application.ports import EvidenceRepository
from nexus.modules.conversation.domain.evidence import EvidenceKind, EvidenceRef
from nexus.modules.conversation.domain.output_policy import Claim, ClaimVerification
from nexus.shared.domain.errors import InvalidValueError

#: 需要证据支撑的核验等级。``NOT_REQUIRED`` 不查，``UNSUPPORTED`` 本来就拦。
_NEEDS_EVIDENCE = frozenset({ClaimVerification.SUPPORTED, ClaimVerification.PARTIALLY_SUPPORTED})


@dataclass(frozen=True, kw_only=True)
class Downgrade:
    """一条被降级的陈述，及其原因。"""

    claim_id: str
    missing_refs: tuple[str, ...] = ()
    malformed_refs: tuple[str, ...] = ()

    @property
    def reason(self) -> str:
        parts: list[str] = []
        if self.missing_refs:
            parts.append(f"证据不存在或不属于本会话: {','.join(self.missing_refs)}")
        if self.malformed_refs:
            parts.append(f"证据引用格式非法: {','.join(self.malformed_refs)}")
        return "；".join(parts) or "证据无效"


@dataclass(frozen=True, kw_only=True)
class VerificationOutcome:
    claims: tuple[Claim, ...]
    downgrades: tuple[Downgrade, ...]

    @property
    def any_downgraded(self) -> bool:
        return bool(self.downgrades)


async def verify_claims(
    claims: Sequence[Claim],
    *,
    repository: EvidenceRepository,
    conversation_id: str,
    trusted_refs: Collection[str] = (),
    requester: str | None = None,
    at: datetime | None = None,
    target_message_id: str | None = None,
) -> VerificationOutcome:
    """核验每条 claim 的证据引用，把验不过的降级为 ``UNSUPPORTED``。

    不变式：``downgrades`` 为空 ⟺ 所有需要证据的 claim 都通过了核验。

    ``trusted_refs`` 是**已经由构造过程核验过**的引用（本轮证据池里的
    ``fact:<id>`` 等）。它们不需要再查库——池是服务端从库里取出来喂给模型的，
    模型引用池里的条目恰恰说明它没在编。``msg`` 引用仍会查库核对会话归属，
    那是防"跨会话引用"的第二道闸，不因为池里有过就跳过。
    """
    if not claims:
        return VerificationOutcome(claims=(), downgrades=())

    parsed: dict[str, list[EvidenceRef]] = {}
    malformed: dict[str, list[str]] = {}
    for claim in claims:
        if claim.verification not in _NEEDS_EVIDENCE:
            continue
        for raw in claim.evidence_refs:
            try:
                parsed.setdefault(claim.claim_id, []).append(EvidenceRef.parse(raw))
            except InvalidValueError:
                malformed.setdefault(claim.claim_id, []).append(raw)

    all_refs = [ref for refs in parsed.values() for ref in refs]
    existing = (
        await repository.find_existing(
            all_refs,
            conversation_id=conversation_id,
            requester=requester,
            at=at,
            target_message_id=target_message_id,
        )
        if all_refs
        else set()
    )
    # Cross-session events must be both in the admitted pool and still authorized.
    existing -= {
        ref.raw
        for ref in all_refs
        if ref.kind is EvidenceKind.EPISODE and ref.raw not in trusted_refs
    }
    existing |= {raw for raw in trusted_refs if raw.startswith(("fact:", "doc:"))}

    verified: list[Claim] = []
    downgrades: list[Downgrade] = []
    for claim in claims:
        if claim.verification not in _NEEDS_EVIDENCE:
            verified.append(claim)
            continue

        missing = tuple(
            ref.raw for ref in parsed.get(claim.claim_id, []) if ref.raw not in existing
        )
        broken = tuple(malformed.get(claim.claim_id, ()))
        if not missing and not broken:
            verified.append(claim)
            continue

        verified.append(replace(claim, verification=ClaimVerification.UNSUPPORTED))
        downgrades.append(
            Downgrade(claim_id=claim.claim_id, missing_refs=missing, malformed_refs=broken)
        )

    return VerificationOutcome(claims=tuple(verified), downgrades=tuple(downgrades))
