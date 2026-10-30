"""领域基类：值对象、实体、聚合根。

约定：

* 值对象用 ``@dataclass(frozen=True, kw_only=True)`` 实现，按值相等；
* 实体按标识判等，而非属性；
* 聚合根负责收集领域事件与维护乐观锁版本号。
"""

from __future__ import annotations

from nexus.shared.domain.events import DomainEvent


class ValueObject:
    """值对象标记基类（无可变状态）。"""


class Entity[IdT]:
    """实体：由标识判等。"""

    id: IdT

    def __init__(self, id: IdT) -> None:
        self.id = id

    def __eq__(self, other: object) -> bool:
        if type(self) is not type(other):
            return False
        return bool(self.id == getattr(other, "id", None))

    def __hash__(self) -> int:
        return hash((type(self).__name__, self.id))

    def __repr__(self) -> str:
        return f"{type(self).__name__}(id={self.id!r})"


class AggregateRoot[IdT](Entity[IdT]):
    """聚合根：事件收集与版本号的唯一持有者。"""

    def __init__(self, id: IdT, *, version: int = 0) -> None:
        super().__init__(id)
        self._version = version
        self._events: list[DomainEvent] = []

    @property
    def version(self) -> int:
        return self._version

    def record_event(self, event: DomainEvent) -> None:
        self._events.append(event)

    def pull_events(self) -> list[DomainEvent]:
        """取出并清空未提交事件。必须在事务提交前调用。"""
        events, self._events = self._events, []
        return events

    @property
    def pending_event_count(self) -> int:
        return len(self._events)
