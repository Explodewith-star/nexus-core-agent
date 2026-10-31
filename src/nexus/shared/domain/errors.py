"""领域错误。

领域层只抛这里的异常，应用层统一转换为 ``Result``，接口层再映射为 HTTP 状态码。
领域层不得引用任何框架（见 .importlinter 的 domain-pure 契约）。
"""

from __future__ import annotations


class DomainError(Exception):
    """所有领域错误的基类。

    ``retryable`` 是**一等属性**而不是 context 里的随手字段：上层必须能
    统一判断"这次失败重试有没有意义"。模型输出不合协议重试一万次也一样，
    而网络抖动值得重试——把两者混为一谈会让同一条消息反复烧模型调用。
    """

    code: str = "domain_error"
    http_status: int = 400
    retryable: bool = False

    def __init__(
        self,
        message: str | None = None,
        *,
        retryable: bool | None = None,
        **context: object,
    ) -> None:
        self.message = message or self.__class__.__doc__ or "领域规则冲突"
        self.context: dict[str, object] = dict(context)
        if retryable is not None:
            self.retryable = retryable
        super().__init__(self.message)

    def __str__(self) -> str:
        if not self.context:
            return self.message
        details = ", ".join(f"{key}={value!r}" for key, value in sorted(self.context.items()))
        return f"{self.message} ({details})"


class InvalidValueError(DomainError):
    """输入值不满足领域要求。"""

    code = "invalid_value"
    http_status = 400


class InvariantViolationError(DomainError):
    """破坏了聚合不变量。"""

    code = "invariant_violation"
    http_status = 422


class ScopeMismatchError(DomainError):
    """事件所属作用域与目标会话不一致。"""

    code = "scope_mismatch"
    http_status = 409


class NotFoundError(DomainError):
    """目标对象不存在。"""

    code = "not_found"
    http_status = 404


class ConcurrencyConflictError(DomainError):
    """乐观锁冲突：聚合在读入后被其他事务修改。"""

    code = "concurrency_conflict"
    http_status = 409


class InsufficientBudgetError(DomainError):
    """自治预算不足，行为被拒绝。"""

    code = "insufficient_budget"
    http_status = 429


class LlmUnavailableError(DomainError):
    """模型调用失败或不可用。上层应降级而非静默失败。

    是否重试由构造方决定（透传 ``LlmCallError.retryable``）：429/5xx/网络
    抖动可重试；4xx 参数错误重试没有意义。
    """

    code = "llm_unavailable"
    http_status = 503
