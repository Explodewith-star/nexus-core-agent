"""领域事件。

领域事件用于表达"聚合内部发生了什么"，由应用层在提交事务时写入 Outbox，
再由 relay 投递到消息中间件。**禁止在事务内直接发布**。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any


def jsonable(value: Any) -> Any:
    """递归转换为可 JSON 序列化的值。"""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(item) for item in value]
    return value


@dataclass(frozen=True, kw_only=True)
class DomainEvent:
    """领域事件基类。事件名默认取类名（过去式命名）。"""

    occurred_at: datetime

    @property
    def event_name(self) -> str:
        return type(self).__name__

    def to_payload(self) -> dict[str, Any]:
        return {key: jsonable(value) for key, value in asdict(self).items()}
