"""回复生成接口的请求 / 响应模型。

这个接口是 ``/internal/`` 前缀下的**调试与联调入口**，不是面向外部调用方的
稳定 API。设计取舍：

* 请求体刻意精简——调用方（curl / 微信通道 / 测试脚本）不必构造完整的
  ``CanonicalEvent``，只提供"这条消息是什么、有没有指向我"；
* 响应体刻意冗余——同时给出**人看的摘要**（``sendable`` / ``reply_text`` /
  ``blocked_reasons``）和**机器用的完整契约**（``response``），
  这样一眼能判断发生了什么，也不必为了拿详情再查一次库；
* 人设（``rules`` / ``persona``）可省略，缺省用内置默认值，
  否则每次 curl 都要背一大段提示词。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from nexus.modules.conversation.domain.output_policy import (
    ClaimVerification,
    DisclosureScope,
)
from nexus.shared.domain.sensitivity import Sensitivity


class ClaimBody(BaseModel):
    """一条待核查的陈述。``evidence_refs`` 为空时会被门禁拦下。"""

    model_config = ConfigDict(extra="forbid")

    claim_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    verification: ClaimVerification = ClaimVerification.NOT_REQUIRED
    evidence_refs: list[str] = Field(default_factory=list)


class SignalBody(BaseModel):
    """渠道侧才知道的"是否指向 Agent"。不能靠文本猜。"""

    model_config = ConfigDict(extra="forbid")

    mentioned: bool = False
    is_direct_message: bool = False
    replies_to_agent: bool = False
    interest_score: float = Field(default=0.0, ge=0.0, le=1.0)


class ReplyRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1)
    tenant_id: str = Field(default="t1", min_length=1)
    workspace_id: str | None = None
    channel_type: str = Field(
        default="internal", min_length=1, description="响应要投递回的渠道类型"
    )
    channel_instance_id: str = Field(
        default="internal", min_length=1, description="响应要投递回的渠道实例"
    )

    message_id: str = Field(min_length=1)
    sender_channel_user_id: str = Field(default="u1", min_length=1)
    text: str = ""
    occurred_at: datetime | None = Field(default=None, description="缺省用服务器当前时间")

    signal: SignalBody = Field(default_factory=SignalBody)
    claims: list[ClaimBody] = Field(default_factory=list)
    memory: str = ""
    recent_messages: str = ""

    rules: str | None = Field(default=None, description="缺省用内置默认规则")
    persona: str | None = Field(default=None, description="缺省用内置默认人格")
    disclosure_scope: DisclosureScope = DisclosureScope.CURRENT_CONVERSATION
    sensitivity: Sensitivity = Sensitivity.PRIVATE
    max_chars: int = Field(default=200, gt=0)


class ResponsePreflightRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str = Field(min_length=1)
    conversation_id: str = Field(min_length=1)
    channel_instance_id: str = Field(min_length=1)
    source_message_id: str = Field(min_length=1)
    response_id: str = Field(min_length=8)
    source_refs: list[str] = Field(default_factory=list, max_length=512)


class DecisionView(BaseModel):
    should_reply: bool
    reason: str
    estimated_cost: int
    confidence: float


class ReplyResponseBody(BaseModel):
    """``sendable`` 是唯一的"到底能不能发"判据，调用方不应自己组合字段判断。"""

    sendable: bool
    action: str = Field(description="reply / no_reply")
    decision: DecisionView
    reply_text: str | None = None
    model_calls: int = 0
    blocked_reasons: list[str] = Field(
        default_factory=list, description="门禁拦截原因，空表示未被拦截"
    )
    evidence_downgrades: list[str] = Field(
        default_factory=list,
        description="证据核验未通过而被降级的陈述及原因；非空说明引用指向了不存在或跨会话的对象",
    )
    audit_reason_code: str = Field(description="写入 chat_actions 的 reason_code")
    budget_initialised: bool = Field(
        default=False,
        description="本次调用是否在内存中新建了预算对象（不代表已落库——只有真发了才落）",
    )
    response: dict[str, Any] = Field(description="完整 CanonicalResponse")
