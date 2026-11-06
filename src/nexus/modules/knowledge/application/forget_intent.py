"""会话内的遗忘意图门（确认式，不自动执行）。

**为什么不自动执行。** 删除不可逆，而"识别遗忘意图"本身有误判空间：
「我忘了成都的地址」不是遗忘请求，「忘掉我住在成都这件事」才是。让模型
直接删，一次误判就永久丢掉用户的记忆——这个代价远高于多问一句。
所以流程固定为：

    用户说"忘掉我的城市" → 门识别到意图 → 落一条 awaiting_confirmation 的请求
    → 回复确认语（**不经模型**） → 用户回"确认" → 执行；其它任何回复都取消

**确认语为什么不经模型。** 让模型生成"要删吗"的问句，它可能在问句里
自行判断该删哪些、甚至在没人确认时就说"已经删好了"。这条回复必须是
确定性模板，且只包含谓语标签，不包含被删内容。

**确认判定为什么不用模型。** "确认/取消"是闭集短词，规则判定准确且零成本；
交给模型只会多一次调用和一个新的误判面。

**意图识别本身仍用模型**，但有前置规则筛：消息里必须同时出现遗忘动词
（忘/删/清除…）和自我指代（我/关于我），否则连一次模型调用都不发。
闲聊里"忘了"出现得太频繁，不筛就等于每条消息都多付一次调用。
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

import structlog

from nexus.modules.knowledge.application.conversation_memory import label_of
from nexus.modules.knowledge.application.forget import ForgetOutcome
from nexus.modules.knowledge.application.ports import (
    ForgetRequestLog,
    IdentityResolver,
    PendingForget,
)
from nexus.modules.knowledge.domain.forget import ForgetRequest
from nexus.modules.knowledge.domain.taxonomy import Predicate, predicate_menu
from nexus.shared.application.llm import LlmCallError, LlmMessage, LlmProvider, LlmRequest, LlmRole

LOGGER = structlog.get_logger(__name__)

#: 遗忘动词。命中一个才有必要往下判断。
_FORGET_VERBS = ("忘", "删", "清除", "清掉", "别记", "不要记", "不要保存", "抹掉")

#: 自我指代。没有它的"忘掉"多半在说别的事（"我忘了密码"）。
_SELF_REFERENCES = ("我", "关于我", "我的")

#: 确认短词。只认**整句就是这些**的，避免"确认一下明天开会时间"被当成同意。
_CONFIRM_WORDS = frozenset(
    {"确认", "确定", "确认删除", "确认忘掉", "是的", "是", "对", "好", "好的", "嗯", "yes", "ok"}
)

#: 取消短词。
_CANCEL_WORDS = frozenset(
    {"取消", "不用", "不用了", "算了", "别删", "不要删", "不", "否", "no", "n"}
)

_SYSTEM_PROMPT = """你在判断用户是不是要求助手忘掉/删除关于他本人的记忆。

只有明确表达"把关于我的某类信息忘掉/删掉"时才算。以下都不算：
- 说自己忘了某事（"我忘了带钥匙"）
- 让对方忘记某事（"你忘了吧"）
- 讨论记忆功能本身

可选的记忆类别（predicate）：
{menu}
commitment：当前会话里由用户明确确认的欠账/承诺记录
episode：本人说过的经历/情节（饮食、休闲等，包含跨会话记录）

输出 JSON：
{{"forget": true/false, "predicates": ["city"], "scope": "some" | "all"}}

规则：
- 用户点名了具体类别 → scope=some，predicates 填对应值
- 用户说"忘掉关于我的所有东西""全部删掉" → scope=all，predicates 为空数组
- 判断不出类别但确实是遗忘请求 → scope=all（确认语会明确说"全部"，用户可取消）
- 不是遗忘请求 → forget=false，predicates 为空数组"""


class ForgetResumer(Protocol):
    """门只需要「执行一条已登记的请求」这一个能力。

    声明成结构型 Protocol 而不是直接要 ``ForgetExecutor``：门不该知道
    执行器还有 ``execute`` / ``submit`` 这些入口，测试也不必造一整个执行器。
    """

    async def resume(self, *, request_id: int, tenant_id: str) -> ForgetOutcome | None: ...


@dataclass(frozen=True, kw_only=True)
class ForgetIntercept:
    """门拦下一条消息后要回的内容。**不经模型**。"""

    reply: str
    action: str
    """``confirmation_requested`` / ``forget_executed`` / ``forget_cancelled`` /
    ``confirmation_expired``。"""


@dataclass(frozen=True, kw_only=True)
class _Intent:
    detected: bool
    predicates: tuple[str, ...] = ()


class ForgetIntentGate:
    """把「用户要求遗忘」翻译成确认 → 执行两步。"""

    def __init__(
        self,
        *,
        llm: LlmProvider,
        identity: IdentityResolver,
        requests: ForgetRequestLog,
        executor: ForgetResumer,
        model: str,
        confirmation_ttl_seconds: int = 900,
        enabled: bool = True,
    ) -> None:
        self._llm = llm
        self._identity = identity
        self._requests = requests
        self._executor = executor
        self._model = model
        self._ttl = timedelta(seconds=confirmation_ttl_seconds)
        self._enabled = enabled

    async def intercept(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        text: str,
        at: datetime,
    ) -> ForgetIntercept | None:
        """返回 ``None`` 表示这条消息与遗忘无关，走正常回复。

        本方法**不得抛异常**：遗忘门是增强项，它坏了最多是"这句话没被当成
        遗忘请求"，而抛出去会让整条消息卡在 pending 反复重试。
        """
        if not self._enabled:
            return None
        body = text.strip()
        if not body:
            return None

        try:
            identity_id = await self._identity.resolve(
                tenant_id=tenant_id,
                channel_type=channel_type,
                channel_instance_id=channel_instance_id,
                channel_user_id=channel_user_id,
                seen_at=at,
            )
            pending = await self._requests.find_pending(
                tenant_id=tenant_id, subject_identity_id=identity_id
            )

            if pending is not None:
                return await self._handle_confirmation(
                    pending=pending,
                    tenant_id=tenant_id,
                    body=body,
                    at=at,
                )

            intent = await self._detect(body)
            if not intent.detected:
                return None
            return await self._ask_for_confirmation(
                intent=intent,
                identity_id=identity_id,
                tenant_id=tenant_id,
                channel_user_id=channel_user_id,
                at=at,
            )
        except Exception as exc:  # pragma: no cover - 兜底，不该发生
            LOGGER.warning("forget_gate.failed", error=str(exc))
            return None

    # ------------------------------------------------------------ 意图识别
    async def _detect(self, body: str) -> _Intent:
        """规则预筛 + 模型判断。预筛不过就不花钱。"""
        if not any(verb in body for verb in _FORGET_VERBS):
            return _Intent(detected=False)
        if not any(reference in body for reference in _SELF_REFERENCES):
            return _Intent(detected=False)

        request = LlmRequest(
            model=self._model,
            messages=(
                LlmMessage(
                    role=LlmRole.SYSTEM, content=_SYSTEM_PROMPT.format(menu=predicate_menu())
                ),
                LlmMessage(role=LlmRole.USER, content=body),
            ),
            temperature=0.0,
            json_mode=True,
        )
        try:
            response = await self._llm.complete(request)
        except LlmCallError as exc:
            LOGGER.warning("forget_gate.detect_failed", error=str(exc))
            return _Intent(detected=False)

        payload = _parse_json(response.text)
        if payload is None or not bool(payload.get("forget")):
            return _Intent(detected=False)

        if str(payload.get("scope") or "").lower() == "all":
            return _Intent(detected=True)
        return _Intent(detected=True, predicates=_known_predicates(payload.get("predicates")))

    # ------------------------------------------------------------ 询问确认
    async def _ask_for_confirmation(
        self,
        *,
        intent: _Intent,
        identity_id: str,
        tenant_id: str,
        channel_user_id: str,
        at: datetime,
    ) -> ForgetIntercept:
        request = ForgetRequest(
            subject_identity_id=identity_id,
            reason="会话内请求",
            predicates=intent.predicates,
            requested_by=channel_user_id,
        )
        await self._requests.open(
            tenant_id=tenant_id,
            request=request,
            requested_by=channel_user_id,
            status="awaiting_confirmation",
            # 用消息时钟：TTL 要拿"两次用户发言之间"的时间差，两个时间必须同源。
            # 混用数据库 now() 会把"确认"永远判成过期（实测踩到）。
            requested_at=at,
        )
        return ForgetIntercept(
            reply=_confirmation_text(intent.predicates), action="confirmation_requested"
        )

    # ------------------------------------------------------------ 处理确认
    async def _handle_confirmation(
        self,
        *,
        pending: PendingForget,
        tenant_id: str,
        body: str,
        at: datetime,
    ) -> ForgetIntercept | None:
        """有待确认请求时，这条消息只可能改变它的命运。

        既不是"确认"也不是"取消"的消息**不执行也保留请求**：用户可能先问了别的，
        下一句才说"确认"。但超过 TTL 就作废，避免"三天后随口一句确认"把数据删了。
        """
        normalized = _normalize(body)

        if normalized in _CANCEL_WORDS:
            changed = await self._requests.transition_confirmation(
                request_id=pending.request_id, tenant_id=tenant_id, status="cancelled", at=at
            )
            if not changed:
                return _unavailable_status()
            return ForgetIntercept(reply="好的，没有删除任何记忆。", action="forget_cancelled")

        if normalized not in _CONFIRM_WORDS:
            return None

        if at - pending.requested_at > self._ttl:
            changed = await self._requests.transition_confirmation(
                request_id=pending.request_id, tenant_id=tenant_id, status="cancelled", at=at
            )
            if not changed:
                return _unavailable_status()
            return ForgetIntercept(
                reply="那次请求已经过期了。如果还要删，请重新告诉我。",
                action="confirmation_expired",
            )

        # 确认即执行：用同一行，不再新开一条。
        changed = await self._requests.transition_confirmation(
            request_id=pending.request_id, tenant_id=tenant_id, status="pending", at=at
        )
        if not changed:
            return _unavailable_status()
        outcome = await self._executor.resume(request_id=pending.request_id, tenant_id=tenant_id)
        if outcome is None:
            return _unavailable_status()
        return ForgetIntercept(
            reply=_result_text(outcome, pending.request.predicates), action="forget_executed"
        )


def _unavailable_status() -> ForgetIntercept:
    return ForgetIntercept(reply="这次无法确认删除状态，需要人工检查。", action="forget_cancelled")


def _confirmation_text(predicates: Sequence[str]) -> str:
    """确认语。必须说清**删什么**，并明确"其它回复都算取消"。"""
    if predicates:
        labels = "、".join(f"「{label_of(item)}」" for item in predicates)
        target = f"关于{labels}的记忆"
    else:
        target = "**关于你的全部记忆**"
    return f'我要删掉{target}，删除后无法恢复。\n回复"确认"执行；回复其它任何内容都视为取消。'


def _result_text(outcome: ForgetOutcome, predicates: Sequence[str]) -> str:
    if not outcome.succeeded:
        return "删除没有完全成功，需要人工检查；暂时不能确认已经删除干净。"
    labels = "、".join(f"「{label_of(item)}」" for item in predicates) if predicates else "全部"
    deleted = (
        outcome.deleted_facts
        + outcome.deleted_candidates
        + outcome.deleted_commitments
        + outcome.deleted_episodes
        + outcome.deleted_vectors
    )
    return f"已经删掉了{labels}相关的内容（{deleted} 条记录，含历史与向量索引）。"


def _normalize(body: str) -> str:
    """去掉标点与空白，只留主体，用于闭集比对。"""
    return re.sub(r"[\s,.!?。！？，、~…]+", "", body).lower()


def _parse_json(raw: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _known_predicates(raw: Any) -> tuple[str, ...]:
    """只收受控词表里的谓词。模型编出来的值直接丢掉。"""
    if not isinstance(raw, list):
        return ()
    known: list[str] = []
    for item in raw:
        if str(item).casefold() in {"episode", "episodes", "经历", "情节"}:
            if "episode" not in known:
                known.append("episode")
            continue
        if str(item).casefold() in {"commitment", "commitments", "欠账", "承诺"}:
            if "commitment" not in known:
                known.append("commitment")
            continue
        try:
            predicate = Predicate(str(item))
        except ValueError:
            continue
        if predicate.value not in known:
            known.append(predicate.value)
    return tuple(known)


__all__ = ["ForgetIntentGate", "ForgetIntercept"]
