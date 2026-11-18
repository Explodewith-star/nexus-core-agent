"""记忆候选验证。

规则按顺序执行，命中即返回。设计原则：**只做保守兜底，不做语义理解。**

例如否定识别：这里只拦截"明确带否定词"的陈述，不试图区分
「不喜欢」和「不错」。真正的语义判断应在模型抽取阶段完成，
领域层的职责是"即使模型判错，也不能让明显的错误进入事实"。

**不处理的规则**：主语非空由 ``MemoryCandidate`` 构造期保证，
因此不在此重复检查——重复检查会产生永远不可达的分支和虚假覆盖率。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from nexus.modules.knowledge.domain.memory import MemoryCandidate, SourceKind, TrustLevel
from nexus.modules.knowledge.domain.taxonomy import Predicate
from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.domain.sensitivity import Sensitivity


class ValidationReason(StrEnum):
    MODEL_INFERENCE_NEVER_FACT = "model_inference_never_fact"
    SECRET_SENSITIVITY = "secret_sensitivity"
    SELF_STATEMENT_MISMATCH = "self_statement_mismatch"
    SOURCE_EVIDENCE_MISMATCH = "source_evidence_mismatch"
    SELF_REFERENCE_MISSING = "self_reference_missing"
    EXPLICIT_PREFERENCE_MISSING = "explicit_preference_missing"
    NEGATION_DETECTED = "negation_detected"
    SOURCE_TRUST_MISMATCH = "source_trust_mismatch"
    THIRD_PARTY_NEEDS_REVIEW = "third_party_needs_review"
    SOURCE_INVALIDATED = "source_invalidated"


class ValidationStatus(StrEnum):
    ACCEPTED = "accepted"
    NEEDS_REVIEW = "needs_review"
    REJECTED = "rejected"
    INVALIDATED = "invalidated"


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
#: 饮食类谓词：必须有"明确偏好标记"才能入库。
#:
#: ``favorite_food`` 已经归一到 ``food_preference``（同一件事只能有一个名字），
#: 所以这条门槛必须同时管两个名字，否则归一本身就把防御绕过去了。
_FOOD_PREDICATES: frozenset[str] = frozenset(
    {Predicate.FAVORITE_FOOD.value, Predicate.FOOD_PREFERENCE.value}
)

_EXPLICIT_PREFERENCE_MARKERS = ("喜欢", "爱吃", "偏爱", "最爱", "最喜欢", "只吃", "不吃", "讨厌")
_EXPLICIT_DISLIKE_MARKERS = ("不喜欢", "不爱", "不吃", "讨厌", "受不了")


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

        if (
            candidate.trust_level is TrustLevel.L2_SELF_STATEMENT
            and not candidate.text_snippet.strip()
        ):
            return self._reject(ValidationReason.SOURCE_EVIDENCE_MISMATCH)

        is_dislike = candidate.predicate == Predicate.DISLIKE.value
        if not is_dislike and self._has_negation(candidate.text_snippet):
            return self._reject(ValidationReason.NEGATION_DETECTED)

        speaker_statement = candidate.trust_level is TrustLevel.L2_SELF_STATEMENT
        if speaker_statement and _refers_to_third_party(candidate.text_snippet):
            # **不丢弃，降级成待审的第三方信息。**
            #
            # 这条规则的原始写法是"必须出现『我』且后面不能跟亲属词"，命中就 reject。
            # 2026-11-12 全量体检发现两处后果：
            # ① 67 条候选里 36 条（54%）被拒，原文是「打桌游」「早11到晚9」「想玩GTA6」——
            #    中文口语普遍省略主语，这条等于要求每句都写「我」；
            # ② 「给你介绍一下 以后叫他洋哥」这类介绍别人的句子含「我同事/我朋友」，
            #    被判成"不是自述"后整条扔掉，于是"介绍过的人"永远进不了记忆。
            #
            # 现在的口径：抽取器本来就已经把主语限制成说话人，所以**省略主语按自述处理**；
            # 只有句子显式指向别人时，才把它降级成第三方（needs_review），而不是丢弃。
            return ValidationResult(
                status=ValidationStatus.NEEDS_REVIEW,
                reasons=(ValidationReason.THIRD_PARTY_NEEDS_REVIEW,),
            )

        if is_dislike:
            if not any(marker in candidate.text_snippet for marker in _EXPLICIT_DISLIKE_MARKERS):
                return self._reject(ValidationReason.EXPLICIT_PREFERENCE_MISSING)
        elif candidate.predicate in _FOOD_PREDICATES and not any(
            marker in candidate.text_snippet for marker in _EXPLICIT_PREFERENCE_MARKERS
        ):
            return self._reject(ValidationReason.EXPLICIT_PREFERENCE_MISSING)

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


def _refers_to_third_party(text: str) -> bool:
    """这句话是不是在说**别人**。

    命中即"降级成第三方待审"，不再当自述落库。两类标志：

    * 转述：「听说…说…我」「据说…」——主语是传话的人；
    * 自己带出亲属/同伴：「我朋友」「我同事」——主语可能是对方。

    **刻意不做语义理解**（和本模块其它规则一致）：只认这几个明确的词，
    认不出来就按自述处理——抽取器已经把主语限制成说话人了，
    这里多拦一次只会把真实自述挡在门外（2026-11-12 实测 54% 被挡）。
    """
    pattern = (
        r"(?:听说|据说).{0,8}(?:说|觉得|认为|告诉|提醒).{0,4}我"
        r"|我(?:朋友|同事|家人|爸爸|妈妈|哥哥|姐姐|弟弟|妹妹|室友|同学|对象|老婆|老公)"
        # 第三人称代词直接当主语：「他养的狗」「她说周末去」
        r"|(?:^|[，。,.;；！？\s])(?:他|她|他们|她们)(?:说|觉得|认为|的|家|养|在)"
        # 常见的中文外号/称谓：「老王养的狗」「小李说」「阿强家」
        r"|(?:老|小|阿)[\u4e00-\u9fff]{1,2}(?:的|说|觉得|认为|养|家)"
    )
    return re.search(pattern, text) is not None
