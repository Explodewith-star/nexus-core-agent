"""回复前的共情评估：先读懂对方此刻的情绪，再决定怎么说。

**为什么要有这一步。** 现有心智模型（M1–M11）解决的是"她自己的状态"——心情、
对某人的态度、关系远近、表达策略。它没解决另一半：**对方此刻处在什么情绪里**。
于是同一句「挺有戏」能回给玩笑，也能回给求助。实测 2026-11-10 的 49 条回复里，
对方说「最近绷太紧了」，她接的是「这牛从吃面直接升级成全身冒火」——技术上没毛病，
但那是没接住人。

**为什么必须是独立一次调用。** 生成是一次性产出，让模型"先评估再生成"做不到：
评估结果只能事后从输出里读，而它本该影响"怎么说"。所以拆成两步：先读对方，
再把读到的结论注入生成指令。代价是一次额外调用，换的是接得住情绪。

**失败必须无声。** 这是增强项，不是主链路：调用失败 / 超时 / 输出不合协议
一律返回 ``None``，主链路照常生成——宁可少一层共情，也不能让人收不到回复。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import structlog

from nexus.shared.application.llm import (
    LlmCallError,
    LlmMessage,
    LlmProvider,
    LlmRequest,
    LlmRole,
    LlmUsage,
)

LOGGER = structlog.get_logger(__name__)

#: 合法的情绪标签。**闭集**：模型给了别的值一律按 ``neutral`` 处理，
#: 不让一个自由的字符串流进 prompt（那等于把提示词交给模型写）。
TONES = frozenset({"sad", "angry", "tired", "joking", "excited", "anxious", "neutral"})

#: 每个标签翻成一句给模型的说明。刻意只写"该怎么办"，不写"他很生气"这种
#: 二次判断——判断已经在这一步做完了，再描述一遍只会让生成模型重复表达。
_TONE_GUIDANCE = {
    "sad": "在难过，这时候陪着比讲道理重要",
    "angry": "在气头上，先顺着他的火说，别急着纠正",
    "tired": "很累，没力气看长篇，话要短",
    "joking": "在开玩笑，接个梗就行，别一本正经",
    "excited": "很有兴致，跟着他的兴奋走，别泼冷水",
    "anxious": "在担心，给确定的答复，别含糊",
}

#: 字段长度上限。读情绪不需要长文本；超了说明模型在写作文。
_MAX_HINT_CHARS = 20

_SYSTEM_PROMPT = """你在判断微信里对方这条消息背后的情绪，以及此刻该怎么回应。

只输出 JSON：
{"tone": "...", "need": "...", "avoid": "..."}

tone 只能取下面之一：
- sad：难过、失落、委屈
- angry：生气、抱怨、骂人（骂第三方也算）
- tired：累、烦、不想动
- joking：开玩笑、调侃、发表情包玩
- excited：兴奋、分享好消息
- anxious：担心、拿不准
- neutral：普通陈述、问事情、寒暄

need：对方此刻最需要的一件事，不超过 12 字，写成动词短语
（例如「有人接住情绪」「给个具体解法」「一起乐一下」「别追问」）。

avoid：此刻会让对方更难受的做法，不超过 12 字，只写动作
（例如「讲道理」「开玩笑」「追问细节」「给建议」）。

判据：看语气词、标点、是不是在骂人 / 自嘲 / 求助 / 分享。
**拿不准就选 neutral，need 和 avoid 都留空**——猜错情绪的代价比不猜大。
不要评论任何人的身份，不要输出 JSON 以外的内容。"""


@dataclass(frozen=True, kw_only=True)
class EmpathyRead:
    """一次共情评估的结果。纯数据，可断言。"""

    tone: str = "neutral"
    need: str = ""
    avoid: str = ""
    usage: LlmUsage = field(default_factory=LlmUsage)
    """这一趟的用量。

    必须带出去：它是一次真实模型调用，不并进成本的话
    ``chat_actions.cost_micro_usd`` 会系统性低估每条回复的真实花费。
    """

    error: str | None = None

    def render(self) -> str:
        """渲染成给生成模型看的一段话。空串表示"没什么要说的"。"""
        guidance = _TONE_GUIDANCE.get(self.tone, "")
        if not guidance and not self.need and not self.avoid:
            return ""
        lines: list[str] = []
        if guidance:
            lines.append(f"对方{guidance}。")
        if self.need:
            lines.append(f"他现在最需要的是：{self.need}。")
        avoid = self.avoid.removeprefix("别")
        if avoid:
            # 去重放在渲染这一层而不是只在解析层：直接构造 EmpathyRead
            # （测试、将来的其他来源）也要能走到这条保护。
            lines.append(f"这时候别{avoid}。")
        return "".join(lines)


class EmpathyReader:
    """读对方情绪。**不抛异常**——它坏了不该让回复发不出去。"""

    def __init__(self, llm: LlmProvider, *, model: str) -> None:
        self._llm = llm
        self._model = model

    async def read(self, *, text: str, context: str = "") -> EmpathyRead | None:
        """返回 ``None`` 表示"这次没读出来"，调用方据此跳过注入。"""
        body = text.strip()
        if not body:
            return None

        user = body
        if context.strip():
            # 只带尾巴：读情绪靠的是最近一两句的语气，不是整段历史。
            user = f"（最近几句，供判断语气用）\n{context.strip()[-600:]}\n\n（对方刚说）\n{body}"

        request = LlmRequest(
            model=self._model,
            messages=(
                LlmMessage(role=LlmRole.SYSTEM, content=_SYSTEM_PROMPT),
                LlmMessage(role=LlmRole.USER, content=user),
            ),
            temperature=0.0,
            # **不能给小预算**：2026-11-10 实测，给 160 时 5 条里 3 条
            # ``unparsable``——模型的思考先吃掉整整 160，正文一个字节都没留下
            # （其中一条只吐了半截 ``{"tone": "anxious",``）。同一个坑在换气
            # 诊断里踩过一次：思考预算必须和正文预算分开留。
            max_output_tokens=1200,
            json_mode=True,
        )
        try:
            response = await self._llm.complete(request)
        except LlmCallError as exc:
            LOGGER.warning("empathy.llm_failed", error=str(exc))
            return None

        parsed = _parse(response.text)
        if parsed is None:
            LOGGER.warning("empathy.unparsable", sample=response.text[:120])
            return EmpathyRead(usage=response.usage, error="unparsable")

        tone, need, avoid = parsed
        return EmpathyRead(tone=tone, need=need, avoid=avoid, usage=response.usage)


def _parse(raw: str) -> tuple[str, str, str] | None:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None

    tone = str(payload.get("tone") or "neutral").strip().lower()
    if tone not in TONES:
        # 闭集之外的标签按 neutral 处理：宁可不多嘴，也不让野字符串进提示词。
        LOGGER.debug("empathy.unknown_tone", tone=tone)
        tone = "neutral"

    need = _hint(payload.get("need"))
    avoid = _hint(payload.get("avoid"))
    return tone, need, avoid


def _hint(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    text = " ".join(raw.split())
    # 模型偶尔会把「别」写进来，渲染时会变成「这时候别别讲道理」。
    text = text.removeprefix("别")
    return text[:_MAX_HINT_CHARS]
