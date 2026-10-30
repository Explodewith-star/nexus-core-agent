"""敏感性等级。

与 CanonicalEvent 里的 ``sensitivity`` 枚举保持一致，顺序即严格程度。
"""

from __future__ import annotations

from enum import StrEnum


class Sensitivity(StrEnum):
    PUBLIC = "public"
    INTERNAL = "internal"
    PRIVATE = "private"
    SECRET = "secret"

    @property
    def rank(self) -> int:
        return _RANK[self]

    def exceeds(self, other: Sensitivity) -> bool:
        """本等级是否比 ``other`` 更敏感。"""
        return self.rank > other.rank


_RANK: dict[Sensitivity, int] = {
    Sensitivity.PUBLIC: 0,
    Sensitivity.INTERNAL: 1,
    Sensitivity.PRIVATE: 2,
    Sensitivity.SECRET: 3,
}
