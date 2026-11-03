"""当前事实与版本链。

对应《开发设计思路》8.5「冲突和时间」：

```text
Old Fact → superseded + valid_to
New Fact → active + supersedes_id
```

**旧事实不物理覆盖。** 这一点是硬要求：用户画像要能回答
"他三个月前是什么状态"，也要能在纠错时追溯"当时依据什么这么说"。

时间语义只做**有效时间**（valid time，事实何时为真），
记录时间（transaction time）由持久化层自动维护。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.domain.sensitivity import Sensitivity


class FactStatus(StrEnum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    RETRACTED = "retracted"


@dataclass(frozen=True, kw_only=True)
class FactRecord(ValueObject):
    """一条事实记录。不可变，变更通过产生新记录表达。"""

    fact_id: str
    subject_identity_id: str
    predicate: str
    value: str
    status: FactStatus
    valid_from: datetime
    source_candidate_id: str
    source_message_id: str | None = None
    sensitivity: Sensitivity = Sensitivity.INTERNAL
    valid_to: datetime | None = None
    supersedes_id: str | None = None
    superseded_by_id: str | None = None
    confidence: float = 1.0

    def __post_init__(self) -> None:
        for name in ("fact_id", "subject_identity_id", "predicate", "source_candidate_id"):
            if not getattr(self, name):
                raise InvalidValueError(f"{name} 不能为空", fact_id=self.fact_id)
        if not 0.0 <= self.confidence <= 1.0:
            raise InvalidValueError("confidence 必须在 [0, 1]", value=self.confidence)
        if self.valid_to is not None and self.valid_to <= self.valid_from:
            raise InvalidValueError(
                "valid_to 必须晚于 valid_from",
                fact_id=self.fact_id,
                valid_from=self.valid_from,
                valid_to=self.valid_to,
            )
        if self.status is FactStatus.ACTIVE and self.valid_to is not None:
            raise InvalidValueError("ACTIVE 事实不得有 valid_to", fact_id=self.fact_id)
        if self.status is FactStatus.SUPERSEDED and (
            self.valid_to is None or self.superseded_by_id is None
        ):
            raise InvalidValueError(
                "SUPERSEDED 事实必须带 valid_to 与 superseded_by_id",
                fact_id=self.fact_id,
            )

    @property
    def key(self) -> tuple[str, str]:
        """唯一性键：同一主语与谓词只允许一条 ACTIVE。"""
        return (self.subject_identity_id, self.predicate)

    @property
    def is_active(self) -> bool:
        return self.status is FactStatus.ACTIVE


@dataclass(frozen=True, kw_only=True)
class FactLedger(ValueObject):
    """事实账本。构造期即校验"同一键至多一条 ACTIVE"。"""

    facts: tuple[FactRecord, ...] = ()

    def __post_init__(self) -> None:
        active_keys = [fact.key for fact in self.facts if fact.status is FactStatus.ACTIVE]
        if len(set(active_keys)) != len(active_keys):
            raise InvalidValueError("同一 (subject, predicate) 存在多条 ACTIVE 事实")
        if len({fact.fact_id for fact in self.facts}) != len(self.facts):
            raise InvalidValueError("fact_id 重复")

    def active(self, subject_identity_id: str, predicate: str) -> FactRecord | None:
        for fact in self.facts:
            matches = (
                fact.subject_identity_id == subject_identity_id
                and fact.predicate == predicate
                and fact.status is FactStatus.ACTIVE
            )
            if matches:
                return fact
        return None

    def history(self, subject_identity_id: str, predicate: str) -> tuple[FactRecord, ...]:
        """按 valid_from 升序返回该键的全部历史（含已取代）。"""
        matched = [
            fact
            for fact in self.facts
            if fact.subject_identity_id == subject_identity_id and fact.predicate == predicate
        ]
        return tuple(sorted(matched, key=lambda item: item.valid_from))

    def publish(self, record: FactRecord) -> FactLedger:
        """发布一条新事实。与既有 ACTIVE 冲突时拒绝，必须走 :meth:`supersede`。"""
        if record.status is not FactStatus.ACTIVE:
            raise InvalidValueError("publish 只接受 ACTIVE 事实", fact_id=record.fact_id)
        if self.active(record.subject_identity_id, record.predicate) is not None:
            raise InvalidValueError(
                "该 (subject, predicate) 已有 ACTIVE 事实，请使用 supersede",
                subject=record.subject_identity_id,
                predicate=record.predicate,
            )
        return replace(self, facts=(*self.facts, record))

    def supersede(
        self,
        *,
        new_fact_id: str,
        subject_identity_id: str,
        predicate: str,
        value: str,
        effective_at: datetime,
        source_candidate_id: str,
        source_message_id: str | None = None,
        sensitivity: Sensitivity = Sensitivity.INTERNAL,
        confidence: float = 1.0,
        recorded_at: datetime | None = None,
    ) -> FactLedger:
        """用新值取代当前 ACTIVE 事实。旧事实保留，标记 valid_to。"""
        current = self.active(subject_identity_id, predicate)
        if current is None:
            raise InvalidValueError(
                "不存在可取代的 ACTIVE 事实",
                subject=subject_identity_id,
                predicate=predicate,
            )

        closed_at = recorded_at or effective_at
        retired = replace(
            current,
            status=FactStatus.SUPERSEDED,
            valid_to=closed_at,
            superseded_by_id=new_fact_id,
        )
        fresh = FactRecord(
            fact_id=new_fact_id,
            subject_identity_id=subject_identity_id,
            predicate=predicate,
            value=value,
            status=FactStatus.ACTIVE,
            valid_from=effective_at,
            source_candidate_id=source_candidate_id,
            source_message_id=source_message_id,
            sensitivity=sensitivity,
            supersedes_id=current.fact_id,
            confidence=confidence,
        )

        remaining = tuple(fact for fact in self.facts if fact.fact_id != current.fact_id)
        return replace(self, facts=(*remaining, retired, fresh))

    def retract(self, fact_id: str, *, at: datetime) -> FactLedger:
        """撤回一条事实（用户要求遗忘或纠错）。物理删除由基础设施执行。"""
        matched = [fact for fact in self.facts if fact.fact_id == fact_id]
        if not matched:
            raise InvalidValueError("事实不存在", fact_id=fact_id)
        target = matched[0]
        if target.status is FactStatus.SUPERSEDED:
            raise InvalidValueError("已被取代的事实无需撤回", fact_id=fact_id)

        retired = replace(
            target,
            status=FactStatus.RETRACTED,
            valid_to=target.valid_to or at,
            superseded_by_id=None,
        )
        remaining = tuple(fact for fact in self.facts if fact.fact_id != fact_id)
        return replace(self, facts=(*remaining, retired))
