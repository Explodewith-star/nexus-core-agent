"""审计留痕 Port。

为什么它是一个独立 Port 而不是各模块自己写 SQL 插 ``audit_log``：

* 审计表**只追加、永不更新删除**（数据库层用 ``REVOKE UPDATE, DELETE`` 强制），
  这条约束要在唯一一处表达，不然迟早有人在别处 update 一下；
* "遗忘执行了"这件事的价值在于**跨模块可自证**——用户删的是他的数据，
  但"我们收到过请求并执行了"必须留痕，否则无法证明合规。

``detail`` 里不要放被删的内容本身：审计是"记住了什么被删"，不是"删掉的备份"。
留了内容就等于没删。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol


@dataclass(frozen=True, kw_only=True)
class AuditEntry:
    tenant_id: str
    action: str
    """动作码，闭集。例：``memory_forgotten``。"""

    outcome: str
    """``completed`` / ``partial`` / ``failed``。"""

    actor_type: str = "system"
    actor_id: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    reason_code: str | None = None
    trace_id: str | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)
    occurred_at: datetime | None = None
    """``None`` 表示用数据库时间。传入时钟时间便于测试断言。"""


class AuditTrail(Protocol):
    async def append(self, entry: AuditEntry) -> None:
        """只追加。实现方不得提供更新/删除路径。"""
        ...
