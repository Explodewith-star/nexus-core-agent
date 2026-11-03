"""证据引用（Evidence Reference）。

回复里的每条"有证据的陈述"都要指向一个可核验的对象。引用用带类型
前缀的字符串表达，避免"同名不同表"的歧义：

    msg:<message_id>    指向 messages 表的一条消息
    fact:<fact_id>      指向 fact_records 的一条事实（P5 接入）
    doc:<document_id>   指向文档片段（P5 接入）

设计要点：

* **解析即校验**：没有类型前缀、或类型未知的字符串直接拒绝，
  不允许"看起来像引用"就算引用；
* **只解析不查库**：本模块是纯领域逻辑，存在性校验由应用层通过
  Port 完成，因此这里可以放心地保持可重放；
* **不猜测意图**：``msg:c1:1001`` 的 ``ref_id`` 是 ``c1:1001`` 整串，
  不做"哦这大概是想表达 conversation:message"的推断。猜错比报错危险。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError

_SEPARATOR = ":"


class EvidenceKind(StrEnum):
    MESSAGE = "msg"
    FACT = "fact"
    DOCUMENT = "doc"
    EPISODE = "episode"


@dataclass(frozen=True, kw_only=True)
class EvidenceRef(ValueObject):
    kind: EvidenceKind
    ref_id: str

    def __post_init__(self) -> None:
        if not self.ref_id:
            raise InvalidValueError("证据引用的 id 不能为空", kind=self.kind.value)

    @property
    def raw(self) -> str:
        """还原成入库/入审计的字符串形态。"""
        return f"{self.kind.value}{_SEPARATOR}{self.ref_id}"

    @classmethod
    def parse(cls, raw: str) -> EvidenceRef:
        text = raw.strip()
        if not text:
            raise InvalidValueError("证据引用不能为空字符串")
        head, separator, tail = text.partition(_SEPARATOR)
        if not separator or not tail:
            raise InvalidValueError(
                "证据引用必须形如 <kind>:<id>",
                raw=raw,
                known_kinds=[kind.value for kind in EvidenceKind],
            )
        try:
            kind = EvidenceKind(head)
        except ValueError as error:
            raise InvalidValueError(
                "未知的证据引用类型",
                raw=raw,
                known_kinds=[kind.value for kind in EvidenceKind],
            ) from error
        return cls(kind=kind, ref_id=tail)
