"""conversation 模块的唯一对外出口。

其他模块只能 import 本模块，不得直接引用 domain / application / infrastructure。
具体导出项在 P1 实现首个垂直切片时补充。
"""

from __future__ import annotations

__all__: list[str] = []
