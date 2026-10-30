"""回复生成用例。

链路：``ParticipationDecision``（已决定要回）→ Prompt 组装 → LLM 调用 → 输出校验。

设计原则（见开发设计思路 2.1）：

* **模型负责表达，代码负责约束**。模型输出的长度、格式、空回复、
  是否违反"不该发就不发"的协议，一律由代码校验，不信任模型自觉；
* 任何校验失败都返回 ``Result`` 的失败分支，不抛异常穿越分层；
* 生成失败不是"沉默"，而是 ``llm_unavailable``——两者在审计上完全不同。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from nexus.modules.conversation.application.prompt import (
    DynamicBlocks,
    StableBlocks,
    assemble_prompt,
)
from nexus.modules.conversation.domain.participation import ParticipationDecision
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.shared.application.clock import Clock
from nexus.shared.application.llm import (
    LlmCallError,
    LlmProvider,
    LlmRequest,
    LlmUsage,
)
from nexus.shared.application.result import Err, Ok, Result
from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import DomainError, InvalidValueError, LlmUnavailableError

_SENTENCE_END = re.compile(r"[。！？!?\.…]")
_MULTI_NEWLINE = re.compile(r"\n{3,}")


@dataclass(frozen=True, kw_only=True)
class ReplyGenerationConfig(ValueObject):
    model: str = "deepseek-flash"
    max_chars: int = 200
    temperature: float = 0.8
    max_output_tokens: int = 400

    def __post_init__(self) -> None:
        if self.max_chars <= 0:
            raise InvalidValueError("max_chars 必须为正")
        if not 0.0 <= self.temperature <= 2.0:
            raise InvalidValueError("temperature 超出范围", value=self.temperature)


@dataclass(frozen=True, kw_only=True)
class ReplyDraft:
    """生成结果。``suppressed`` 表示模型判断不该发（协议内的沉默）。"""

    text: str
    model: str
    usage: LlmUsage
    latency_ms: int
    suppressed: bool = False
    reason: str = ""
    truncated: bool = False


@dataclass(frozen=True, kw_only=True)
class GenerateReplyCommand:
    conversation_id: str
    message: IncomingMessage
    decision: ParticipationDecision
    stable: StableBlocks
    message_text: str | None = None
    """待回复消息的正文。

    必须显式传入：``IncomingMessage`` 只承载消息标识（ID / 发送者 / 时间），
    正文由渠道适配器解析后单独携带。早先的实现误把 ``message_id`` 当作
    正文塞进 prompt，模型看到的是一条 ID，于是对所有消息都判断"不值得回"。
    """
    memory: str = ""
    recent_messages: str = ""
    extra_instruction: str = ""


class ReplyGenerator:
    def __init__(
        self,
        llm: LlmProvider,
        clock: Clock,
        config: ReplyGenerationConfig | None = None,
    ) -> None:
        self._llm = llm
        self._clock = clock
        self._config = config or ReplyGenerationConfig()

    async def generate(self, command: GenerateReplyCommand) -> Result[ReplyDraft, DomainError]:
        config = self._config
        prompt = assemble_prompt(
            command.stable,
            DynamicBlocks(
                memory=command.memory,
                recent_messages=command.recent_messages,
                instruction=self._instruction(command),
            ),
        )

        request = LlmRequest(
            model=config.model,
            messages=prompt.messages,
            temperature=config.temperature,
            max_output_tokens=config.max_output_tokens,
            json_mode=True,
        )

        try:
            response = await self._llm.complete(request)
        except LlmCallError as exc:
            return Err(
                LlmUnavailableError("模型调用失败", detail=str(exc), retryable=exc.retryable)
            )

        parsed = _parse(response.text, max_chars=config.max_chars)
        if parsed is None:
            return Err(
                InvalidValueError(
                    "模型输出不符合约定格式",
                    sample=response.text[:120],
                )
            )

        return Ok(
            ReplyDraft(
                text=parsed.text,
                model=response.model,
                usage=response.usage,
                latency_ms=response.latency_ms,
                suppressed=parsed.suppressed,
                reason=parsed.reason,
                truncated=parsed.truncated,
            )
        )

    def _instruction(self, command: GenerateReplyCommand) -> str:
        config = self._config
        body = (command.message_text or "").strip()
        lines = [
            f"对方这条消息（消息ID {command.message.message_id}）：",
            body if body else "（无文本内容，可能是图片、语音或表情）",
            f"回复理由：{command.decision.reason.value}",
            f"字数上限：{config.max_chars} 字，超出会被截断。",
            '输出 JSON：{"should_send": true/false, "reply": "...", "reason": "..."}',
            "如果这条消息不值得回复（例如只是寒暄、表情、或与你无关），should_send 设为 false。",
        ]
        if command.extra_instruction:
            lines.append(command.extra_instruction)
        return "\n".join(lines)


@dataclass(frozen=True, kw_only=True)
class _ParsedReply:
    text: str
    suppressed: bool
    reason: str
    truncated: bool


def _parse(raw: str, *, max_chars: int) -> _ParsedReply | None:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None

    should_send = payload.get("should_send", True)
    if isinstance(should_send, str):
        should_send = should_send.strip().lower() == "true"
    if not isinstance(should_send, bool):
        return None

    reply = payload.get("reply", "")
    if not isinstance(reply, str):
        return None

    reason = payload.get("reason", "")
    reason_text = reason.strip() if isinstance(reason, str) else ""

    text = _normalize(reply)
    if not should_send:
        return _ParsedReply(
            text="", suppressed=True, reason=reason_text or "model_declined", truncated=False
        )
    if not text:
        return _ParsedReply(
            text="", suppressed=True, reason=reason_text or "empty_reply", truncated=False
        )

    truncated_text, was_truncated = _truncate(text, max_chars)
    return _ParsedReply(
        text=truncated_text, suppressed=False, reason=reason_text, truncated=was_truncated
    )


def _normalize(text: str) -> str:
    return _MULTI_NEWLINE.sub("\n\n", text.strip())


def _truncate(text: str, max_chars: int) -> tuple[str, bool]:
    """超长时在句末截断，避免把句子切一半。"""
    if len(text) <= max_chars:
        return text, False

    window = text[:max_chars]
    cut = -1
    for match in _SENTENCE_END.finditer(window):
        cut = match.end()
    if cut > 0:
        return window[:cut], True
    return window[: max_chars - 1] + "…", True
