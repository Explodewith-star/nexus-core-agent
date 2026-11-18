"""记忆信任等级与候选事实。

对应《开发设计思路》8.3 / 8.4：

```text
L0  固定代码和安全策略        —— 不可被任何内容修改
L1  管理员批准配置            —— 人工确认
L2  用户对自己的明确陈述       —— 可直接形成事实
L3  公共事件描述              —— 可形成事实，需来源可查
L4  第三方对他人的陈述         —— 只能形成 Claim，不能直接改他人画像
L5  模型推断或不受信内容       —— 永不成为事实
```

**数值越大越不可信。** 用 IntEnum 是为了能比较，但请始终通过语义属性
（``can_assert_fact`` / ``requires_review``）判断，而不是直接比较数字。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum, StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError
from nexus.shared.domain.sensitivity import Sensitivity


class TrustLevel(IntEnum):
    L0_SYSTEM = 0
    L1_ADMIN = 1
    L2_SELF_STATEMENT = 2
    L3_PUBLIC_EVENT = 3
    L4_THIRD_PARTY = 4
    L5_MODEL_INFERENCE = 5

    @property
    def can_assert_fact(self) -> bool:
        """能否不经人工干预直接成为事实。"""
        return self in {TrustLevel.L0_SYSTEM, TrustLevel.L1_ADMIN, TrustLevel.L2_SELF_STATEMENT}

    @property
    def requires_review(self) -> bool:
        """是否必须人工确认才能成为事实。"""
        return self is TrustLevel.L4_THIRD_PARTY

    @property
    def never_fact(self) -> bool:
        """是否永远不能成为事实。"""
        return self is TrustLevel.L5_MODEL_INFERENCE


class SourceKind(StrEnum):
    MESSAGE = "message"
    TOOL_RESULT = "tool_result"
    DOCUMENT = "document"
    ADMIN_CONFIG = "admin_config"
    MODEL_INFERENCE = "model_inference"


@dataclass(frozen=True, kw_only=True)
class MemoryCandidate(ValueObject):
    """待验证的记忆候选。模型只能产出候选，且每条候选必须指向原始消息。"""

    candidate_id: str
    subject_identity_id: str
    predicate: str
    #: 领域内的具体对象（游戏名 / 生活领域）。``""`` = 无下级对象。
    #: F1 之后它和 predicate 一起构成事实的键，见 `FactRecord.key`。
    scope: str = ""
    value: str
    source_kind: SourceKind
    trust_level: TrustLevel
    occurred_at: datetime
    source_message_id: str
    source_ref: str = ""
    stated_by_identity_id: str | None = None
    text_snippet: str = ""
    sensitivity: Sensitivity = Sensitivity.INTERNAL

    def __post_init__(self) -> None:
        for name in (
            "candidate_id",
            "subject_identity_id",
            "predicate",
            "source_message_id",
        ):
            if not getattr(self, name):
                raise InvalidValueError(f"{name} 不能为空", candidate_id=self.candidate_id)
        if not self.value.strip():
            raise InvalidValueError("value 不能为空白", candidate_id=self.candidate_id)

    @property
    def is_about_speaker(self) -> bool:
        """陈述的是否为发言者本人。"""
        return (
            self.stated_by_identity_id is not None
            and self.stated_by_identity_id == self.subject_identity_id
        )

    @property
    def is_third_party_claim(self) -> bool:
        """是否为"别人说他"——典型 L4 场景。"""
        return self.stated_by_identity_id is not None and not self.is_about_speaker
