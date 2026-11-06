"""可观测性 Port。

分层考虑：应用层只依赖本模块的 ``Tracer`` 协议，不依赖 OpenTelemetry SDK。
这样：

* 测试里可以用 ``InMemoryTracer`` 断言"到底记录了什么"；
* 未配置 exporter 时用 ``NoopTracer``，零开销；
* 将来更换后端（Jaeger / Tempo / Langfuse / 自建）只改 infra 实现。
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext
from typing import Protocol, runtime_checkable

AttributeValue = str | int | float | bool


@runtime_checkable
class Span(Protocol):
    """一个操作区间。实现必须保证 ``__exit__`` 一定会被调用。"""

    def set_attribute(self, key: str, value: AttributeValue) -> None: ...

    def set_attributes(self, attributes: Mapping[str, AttributeValue]) -> None: ...

    def add_event(
        self, name: str, attributes: Mapping[str, AttributeValue] | None = None
    ) -> None: ...

    def record_error(self, error: BaseException) -> None: ...

    def set_ok(self) -> None: ...


@runtime_checkable
class Tracer(Protocol):
    """创建 span 的工厂。"""

    def span(
        self, name: str, attributes: Mapping[str, AttributeValue] | None = None
    ) -> AbstractContextManager[Span]: ...

    @property
    def trace_id(self) -> str | None:
        """当前活动 trace 的标识；无活动 trace 时返回 None。"""
        ...


def observe_span(
    tracer: Tracer | None,
    name: str,
    attributes: Mapping[str, AttributeValue] | None = None,
) -> AbstractContextManager[Span | None]:
    return nullcontext() if tracer is None else tracer.span(name, attributes)
