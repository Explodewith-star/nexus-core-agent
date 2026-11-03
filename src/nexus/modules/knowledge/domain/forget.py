"""遗忘（Forget）计划。

《开发设计思路》8.6 要求：删除必须覆盖**结构化事实、向量、图谱投影、
摘要、缓存和未处理候选**。

领域层的职责不是执行删除，而是**完整表达"要删哪些地方"**——
漏掉任何一处，就会出现"用户说忘掉，但语义检索还能召回"的情况。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError


class ForgetTarget(StrEnum):
    STRUCTURED_FACT = "structured_fact"
    FACT_HISTORY = "fact_history"
    VECTOR_INDEX = "vector_index"
    GRAPH_PROJECTION = "graph_projection"
    SUMMARY = "summary"
    CACHE = "cache"
    PENDING_CANDIDATE = "pending_candidate"
    COMMITMENT = "commitment"
    EPISODE = "episode"
    SOCIAL = "social"
    AUDIT_NOTE = "audit_note"


#: 默认必须覆盖的目标。``AUDIT_NOTE`` 不在其中：审计留痕不删除，
#: 只记录"用户要求遗忘"这一事件本身。
DEFAULT_TARGETS: frozenset[ForgetTarget] = frozenset(
    {
        ForgetTarget.STRUCTURED_FACT,
        ForgetTarget.FACT_HISTORY,
        ForgetTarget.VECTOR_INDEX,
        ForgetTarget.GRAPH_PROJECTION,
        ForgetTarget.SUMMARY,
        ForgetTarget.CACHE,
        ForgetTarget.PENDING_CANDIDATE,
        ForgetTarget.COMMITMENT,
        ForgetTarget.EPISODE,
        ForgetTarget.SOCIAL,
    }
)


@dataclass(frozen=True, kw_only=True)
class ForgetRequest(ValueObject):
    """一次遗忘请求。"""

    subject_identity_id: str
    reason: str = ""
    predicates: tuple[str, ...] = ()
    targets: frozenset[ForgetTarget] = DEFAULT_TARGETS
    requested_by: str = ""

    def __post_init__(self) -> None:
        if not self.subject_identity_id:
            raise InvalidValueError("subject_identity_id 不能为空")
        if not self.targets:
            raise InvalidValueError("targets 不能为空")
        if ForgetTarget.AUDIT_NOTE in self.targets:
            raise InvalidValueError(
                "审计留痕不可删除；遗忘本身必须留痕",
                targets=sorted(item.value for item in self.targets),
            )

    @property
    def covers_all_defaults(self) -> bool:
        """是否覆盖了全部必需目标（漏一项就意味着会残留）。"""
        return self.targets >= DEFAULT_TARGETS

    @property
    def missing_targets(self) -> tuple[ForgetTarget, ...]:
        return tuple(sorted(DEFAULT_TARGETS - self.targets, key=lambda item: item.value))

    def applies_to(self, predicate: str) -> bool:
        """空谓词列表表示该主体的全部事实。"""
        return not self.predicates or predicate in self.predicates
