"""Tracer 实现：Noop / InMemory / 本地结构化日志 / OpenTelemetry。

OpenTelemetry 是**可选依赖**：未安装时 ``configure_tracing`` 返回 NoopTracer，
并给出一次明确警告，绝不因为可观测性缺失而让业务崩溃。
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any
from uuid import uuid4

import structlog

from nexus.shared.application.clock import Clock
from nexus.shared.application.tracing import AttributeValue, Span

LOGGER = logging.getLogger("nexus.observability")


# ---------------------------------------------------------------------- Noop


@dataclass
class NoopSpan:
    def set_attribute(self, key: str, value: AttributeValue) -> None:
        return None

    def set_attributes(self, attributes: Mapping[str, AttributeValue]) -> None:
        return None

    def add_event(self, name: str, attributes: Mapping[str, AttributeValue] | None = None) -> None:
        return None

    def record_error(self, error: BaseException) -> None:
        return None

    def set_ok(self) -> None:
        return None


@dataclass(frozen=True)
class NoopTracer:
    @contextmanager
    def span(
        self, name: str, attributes: Mapping[str, AttributeValue] | None = None
    ) -> Iterator[NoopSpan]:
        yield NoopSpan()

    @property
    def trace_id(self) -> str | None:
        return None


# ---------------------------------------------------------------------- 内存


@dataclass
class RecordedSpan:
    """测试用：把 span 的生命周期记录成可断言的结构。"""

    name: str
    attributes: dict[str, AttributeValue] = field(default_factory=dict)
    events: list[tuple[str, dict[str, AttributeValue]]] = field(default_factory=list)
    errors: list[BaseException] = field(default_factory=list)
    status: str = "unset"

    def set_attribute(self, key: str, value: AttributeValue) -> None:
        self.attributes[key] = value

    def set_attributes(self, attributes: Mapping[str, AttributeValue]) -> None:
        self.attributes.update(attributes)

    def add_event(self, name: str, attributes: Mapping[str, AttributeValue] | None = None) -> None:
        self.events.append((name, dict(attributes or {})))

    def record_error(self, error: BaseException) -> None:
        self.errors.append(error)
        self.status = "error"

    def set_ok(self) -> None:
        if self.status != "error":
            self.status = "ok"


@dataclass
class InMemoryTracer:
    spans: list[RecordedSpan] = field(default_factory=list)
    _active: list[RecordedSpan] = field(default_factory=list)

    @contextmanager
    def span(
        self, name: str, attributes: Mapping[str, AttributeValue] | None = None
    ) -> Iterator[RecordedSpan]:
        recorded = RecordedSpan(name=name, attributes=dict(attributes or {}))
        self.spans.append(recorded)
        self._active.append(recorded)
        try:
            yield recorded
        except BaseException as exc:
            recorded.record_error(exc)
            raise
        else:
            recorded.set_ok()
        finally:
            self._active.pop()

    @property
    def trace_id(self) -> str | None:
        return "in-memory" if self._active else None

    def named(self, name: str) -> list[RecordedSpan]:
        return [span for span in self.spans if span.name == name]


@dataclass(frozen=True)
class _LogContext:
    trace_id: str
    operation_id: str
    attributes: Mapping[str, AttributeValue]


_LOG_CONTEXT: ContextVar[_LogContext | None] = ContextVar("nexus_log_trace", default=None)


def current_trace_attributes() -> Mapping[str, AttributeValue]:
    context = _LOG_CONTEXT.get()
    return dict(context.attributes) if context is not None else {}


class LoggingTracer:
    """Local structured spans without an SDK or exporting message contents.

    **默认不把 span 写进 INFO 日志**（2026-11-25 加）。实测一天里
    ``span.started`` + ``span.finished`` 占日志体积的 **96%**
    （3 小时 15.9MB / 16.5MB），而且每条都带完整 attributes——真要查一条
    消息为什么没回，得先在这堆噪声里翻。现在降为 DEBUG，需要时用
    ``NEXUS_LOG_SPAN_EVENTS=true`` 打开（``configure_logging`` 会把级别设成
    DEBUG 或 INFO）。传播到 OTel 的那条路不受影响。
    """

    def __init__(self, clock: Clock, *, log_events: bool = False) -> None:
        self._clock = clock
        self._logger = structlog.get_logger("nexus.observability")
        self._log_events = log_events

    @contextmanager
    def span(
        self, name: str, attributes: Mapping[str, AttributeValue] | None = None
    ) -> Iterator[RecordedSpan]:
        parent = _LOG_CONTEXT.get()
        operation_id = uuid4().hex
        inherited = dict(parent.attributes) if parent is not None else {}
        inherited.update(attributes or {})
        context = _LogContext(
            trace_id=parent.trace_id if parent is not None else operation_id,
            operation_id=operation_id,
            attributes=inherited,
        )
        token = _LOG_CONTEXT.set(context)
        recorded = RecordedSpan(name=name, attributes=inherited.copy())
        started_at = self._clock.now().isoformat()
        started = perf_counter()
        common = {
            "span_name": name,
            "trace_id": context.trace_id,
            "operation_id": operation_id,
            "parent_operation_id": parent.operation_id if parent is not None else None,
            "started_at": started_at,
        }
        try:
            self._logger.log(
                self._level,
                "span.started",
                **common,
                attributes=recorded.attributes.copy(),
            )
            try:
                yield recorded
            except BaseException as exc:
                recorded.record_error(exc)
                raise
            else:
                recorded.set_ok()
            finally:
                self._logger.log(
                    self._level,
                    "span.finished",
                    **common,
                    finished_at=self._clock.now().isoformat(),
                    duration_ms=round((perf_counter() - started) * 1000, 3),
                    status=recorded.status,
                    attributes=recorded.attributes,
                    events=recorded.events,
                    error_types=[type(error).__name__ for error in recorded.errors],
                )
        finally:
            _LOG_CONTEXT.reset(token)

    @property
    def _level(self) -> int:
        return logging.INFO if self._log_events else logging.DEBUG

    @property
    def trace_id(self) -> str | None:
        active = _LOG_CONTEXT.get()
        return active.trace_id if active is not None else None


# ---------------------------------------------------------------------- OTel


class OtelTracer:
    """桥接 OpenTelemetry SDK。仅在 SDK 可用时构造。"""

    def __init__(self, tracer: Any) -> None:
        self._tracer = tracer

    @contextmanager
    def span(
        self, name: str, attributes: Mapping[str, AttributeValue] | None = None
    ) -> Iterator[_OtelSpanAdapter]:
        with self._tracer.start_as_current_span(name, attributes=dict(attributes or {})) as raw:
            adapter = _OtelSpanAdapter(raw)
            try:
                yield adapter
            except BaseException as exc:
                adapter.record_error(exc)
                raise
            else:
                adapter.set_ok()

    @property
    def trace_id(self) -> str | None:
        try:
            from opentelemetry import trace

            ctx = trace.get_current_span().get_span_context()
            if not ctx.is_valid:
                return None
            return format(ctx.trace_id, "032x")
        except Exception:
            return None


class _OtelSpanAdapter:
    def __init__(self, raw: Any) -> None:
        self._raw = raw

    def set_attribute(self, key: str, value: AttributeValue) -> None:
        self._raw.set_attribute(key, value)

    def set_attributes(self, attributes: Mapping[str, AttributeValue]) -> None:
        self._raw.set_attributes(dict(attributes))

    def add_event(self, name: str, attributes: Mapping[str, AttributeValue] | None = None) -> None:
        self._raw.add_event(name, dict(attributes or {}))

    def record_error(self, error: BaseException) -> None:
        from opentelemetry.trace import Status, StatusCode

        self._raw.record_exception(error)
        self._raw.set_status(Status(StatusCode.ERROR, str(error)))

    def set_ok(self) -> None:
        from opentelemetry.trace import Status, StatusCode

        if self._raw.is_recording():
            self._raw.set_status(Status(StatusCode.OK))


def configure_tracing(
    *,
    service_name: str = "nexus",
    console: bool = False,
    otlp_endpoint: str | None = None,
    sampler_ratio: float = 1.0,
) -> Any:
    """构建 Tracer。SDK 不可用时退回 NoopTracer 并警告一次。"""
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import (
            BatchSpanProcessor,
            ConsoleSpanExporter,
        )
        from opentelemetry.sdk.trace.sampling import TraceIdRatioBased
    except ImportError:
        LOGGER.warning(
            "OpenTelemetry SDK 未安装，可观测性降级为 Noop。"
            "安装：uv add opentelemetry-sdk opentelemetry-exporter-otlp"
        )
        return NoopTracer()

    provider = TracerProvider(
        resource=Resource.create({"service.name": service_name}),
        sampler=TraceIdRatioBased(sampler_ratio),
    )
    if console:
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
    if otlp_endpoint:
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )
        except ImportError:
            LOGGER.warning("OTLP exporter 未安装，跳过 OTLP 上报")
        else:
            provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint))
            )

    trace.set_tracer_provider(provider)
    return OtelTracer(provider.get_tracer(service_name))


def span_attributes(**attributes: AttributeValue) -> dict[str, AttributeValue]:
    """过滤掉 None，避免 span 属性里出现 "None" 字符串。"""
    return {key: value for key, value in attributes.items() if value is not None}


__all__ = [
    "InMemoryTracer",
    "LoggingTracer",
    "NoopSpan",
    "NoopTracer",
    "OtelTracer",
    "RecordedSpan",
    "Span",
    "configure_tracing",
    "span_attributes",
]
