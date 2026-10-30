"""记忆候选验证。

规则按顺序执行，命中即返回。设计原则：**只做保守兜底，不做语义理解。**

例如否定识别：这里只拦截"明确带否定词"的陈述，不试图区分
「不喜欢」和「不错」。真正的语义判断应在模型抽取阶段完成，
领域层的职责是"即使模型判错，也不能让明显的错误进入事实"。

**不处理的规则**：主语非空由 ``MemoryCandidate`` 构造期保证，
因此不在此重复检查——重复检查会产生永远不可达的分支和虚假覆盖率。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from nexus.modules.knowledge.domain.memory import MemoryCandidate, SourceKind, TrustLevel
from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.domain.sensitivity import Sensitivity


class ValidationReason(StrEnum):
    MODEL_INFERENCE_NEVER_FACT = "model_inference_never_fact"
    SECRET_SENSITIVITY = "secret_sensitivity"
    SELF_STATEMENT_MISMATCH = "self_statement_mismatch"
    NEGATION_DETECTED = "negation_detected"
    SOURCE_TRUST_MISMATCH = "source_trust_mismatch"
    THIRD_PARTY_NEEDS_REVIEW = "third_party_needs_review"


class ValidationStatus(StrEnum):
    ACCEPTED = "accepted"
    NEEDS_REVIEW = "needs_review"
    REJECTED = "rejected"


@dataclass(frozen=True, kw_only=True)
class ValidationResult:
    status: ValidationStatus
    reasons: tuple[ValidationReason, ...] = ()

    @property
    def accepted(self) -> bool:
        return self.status is ValidationStatus.ACCEPTED

    @property
    def needs_review(self) -> bool:
        return self.status is ValidationStatus.NEEDS_REVIEW


@dataclass(frozen=True, kw_only=True)
class ValidationConfig(ValueObject):
    """否定标记。刻意短小，只覆盖明确的否定表达。"""

    negation_markers: tuple[str, ...] = (
        "不是",
        "并不",
        "没有",
        "不再",
        "不适合",
        "不喜欢",
        "从来没",
        "并非",
    )
    secret_blocks_memory: bool = True

    def __post_init__(self) -> None:
        if not self.negation_markers:
            raise InvalidValueError("否定标记列表不能为空")


#: 各信任等级允许的来源。缺失即视为不限制。
_ALLOWED_SOURCES: dict[TrustLevel, frozenset[SourceKind]] = {
    TrustLevel.L1_ADMIN: frozenset({SourceKind.ADMIN_CONFIG}),
    TrustLevel.L2_SELF_STATEMENT: frozenset({SourceKind.MESSAGE}),
    TrustLevel.L3_PUBLIC_EVENT: frozenset(
        {SourceKind.MESSAGE, SourceKind.DOCUMENT, SourceKind.TOOL_RESULT}
    ),
    TrustLevel.L4_THIRD_PARTY: frozenset({SourceKind.MESSAGE}),
}


class MemoryValidator:
    """无状态验证器。同一候选永远得到同一结论。"""

    def __init__(self, config: ValidationConfig | None = None) -> None:
        self._config = config or ValidationConfig()

    def validate(self, candidate: MemoryCandidate) -> ValidationResult:
        if candidate.trust_level.never_fact:
            return self._reject(ValidationReason.MODEL_INFERENCE_NEVER_FACT)

        if self._config.secret_blocks_memory and candidate.sensitivity is Sensitivity.SECRET:
            return self._reject(ValidationReason.SECRET_SENSITIVITY)

        if candidate.trust_level is TrustLevel.L2_SELF_STATEMENT and not candidate.is_about_speaker:
            return self._reject(ValidationReason.SELF_STATEMENT_MISMATCH)

        if self._has_negation(candidate.text_snippet):
            return self._reject(ValidationReason.NEGATION_DETECTED)

        allowed = _ALLOWED_SOURCES.get(candidate.trust_level)
        if allowed is not None and candidate.source_kind not in allowed:
            return self._reject(ValidationReason.SOURCE_TRUST_MISMATCH)

        if candidate.trust_level.requires_review:
            return ValidationResult(
                status=ValidationStatus.NEEDS_REVIEW,
                reasons=(ValidationReason.THIRD_PARTY_NEEDS_REVIEW,),
            )

        return ValidationResult(status=ValidationStatus.ACCEPTED)

    # ------------------------------------------------------------------ 内部
    def _has_negation(self, text: str) -> bool:
        return any(marker in text for marker in self._config.negation_markers)

    @staticmethod
    def _reject(reason: ValidationReason) -> ValidationResult:
        return ValidationResult(status=ValidationStatus.REJECTED, reasons=(reason,))
