"""入站消息 → 回复生成的桥接。

此前系统缺了这一环：通道把 ``CanonicalEvent`` 推到 ``/events`` 之后，
平台只把它**入库**就结束了；``ProduceResponseHandler`` 明明写好了，
却只能靠手工 ``POST /internal/replies`` 触发。于是"有人 @ 它"和
"它回一句"之间没有任何东西连着。

**为什么是扫表，不是在 ``/events`` 里顺手调用**

* 一次 LLM 调用 3~8 秒。在 HTTP 请求里同步等，通道侧的 ``HttpSink``
  必然超时，而且超时后通道会重投——同一条消息被生成两遍；
* ``asyncio.create_task`` 是 fire-and-forget，进程重启就丢，且无法观察；
* 消息本来就落在 ``messages`` 表里，扫表是最省事的可靠队列。
  消息丢了平台不会假装处理过（见 ``PendingMessageQuery`` 的失败方向）。

**为什么"处理过"的判定是 ``chat_actions`` 而不是别的**

那张表每次决策都写一条，**包括 ``no_reply``**。它本来就是"这条我想过
没有"的审计流，复用它既不用建新表，也不会出现"审计说没想过、队列说
处理过了"的两份真相。

**轮询节奏即风控**

``batch_limit`` 默认 1、``interval_seconds`` 默认 3 秒：一次只决定一条，
决定完再睡。真实微信通道受 wechatauto 的 rhythm 约束（calm 档写动作间隔
6~14 秒、5 分钟内最多 3 次），平台侧若比它激进，风控看到的仍是机器节奏。
"""

from __future__ import annotations

import asyncio
import contextlib
import random
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import structlog

from nexus.modules.conversation.application.ports import PendingMessage, PendingMessageQuery
from nexus.modules.conversation.application.produce_response import (
    ProduceResponseCommand,
    ProduceResponseHandler,
    reason_code,
)
from nexus.modules.conversation.application.prompt import (
    DEFAULT_PERSONA,
    DEFAULT_RULES,
    StableBlocks,
)
from nexus.modules.conversation.domain.participation import ParticipationSignal
from nexus.modules.conversation.domain.value_objects import ConversationKind, IncomingMessage
from nexus.shared.application.clock import Clock
from nexus.shared.application.result import Err


@dataclass(frozen=True, kw_only=True)
class AutoReplyConfig:
    """桥接策略。

    ``agent_channel_user_id`` 是硬需求而非可选优化：没有它就分不清
    "别人发的"和"我自己发的"，Agent 会把刚说出去的话当新消息再回一遍。
    组合根在它为空的条件下不会构建 worker。
    """

    agent_channel_user_id: str
    lookback_seconds: int = 300
    batch_limit: int = 1
    rules: str = DEFAULT_RULES
    persona: str = DEFAULT_PERSONA

    think_delay_seconds: tuple[float, float] = (4.0, 18.0)
    """看到消息到开始生成之间的随机等待。

    这不是仪式感，是风控。实测真人回复延迟在 5~30 秒之间且**每次都不同**，
    而机器是稳定的 2~3 秒——"稳定"本身就是最强的指纹。真实微信通道若以
    固定短延迟回应，等于把"我是程序"写在每条消息的元数据里。

    ``(0.0, 0.0)`` 关闭（测试用）。
    """

    random_seed: int | None = None
    """固定随机种子供测试断言；生产留 None。"""

    def __post_init__(self) -> None:
        if not self.agent_channel_user_id:
            raise ValueError("agent_channel_user_id 不能为空：否则无法区分自己发的消息")
        low, high = self.think_delay_seconds
        if low < 0 or high < low:
            raise ValueError("think_delay_seconds 必须是 (low, high) 且 0 <= low <= high")


@dataclass(frozen=True, kw_only=True)
class AutoReplyTick:
    """一次扫描的结果，供日志与测试断言。"""

    scanned: int = 0
    message_id: str | None = None
    replied: bool = False
    reason_code: str | None = None
    error: str | None = None


# ---------------------------------------------------------------- 信号提取


def _text_of(content: Mapping[str, Any]) -> str | None:
    """把 ``text`` 段落拼回正文。

    只取 text 段：``quote`` 段是被引用的**别人的话**，混进正文会让模型
    把引用内容当成本次提问；``system`` 段（拍一拍等）同理。
    """
    parts = content.get("parts")
    if not isinstance(parts, list):
        return None
    texts = [
        part["text"]
        for part in parts
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
    ]
    joined = "\n".join(text for text in texts if text.strip()).strip()
    return joined or None


def _mentions(content: Mapping[str, Any], agent_id: str) -> bool:
    """``@`` 是否指向 Agent。

    注意**不**把 ``kind == "all"`` 当成 @ 我：群里 @所有人 很频繁，
    那样会让 Agent 对每条公告都跳出来。
    """
    mentions = content.get("mentions")
    if not isinstance(mentions, list):
        return False
    return any(
        isinstance(item, dict) and item.get("channel_user_id") == agent_id for item in mentions
    )


def _quotes_agent(content: Mapping[str, Any], agent_id: str) -> bool:
    """本条消息是否引用了 Agent 说过的话。

    微信桌面通道的 refermsg 只给被引用者，因此拿 ``quoted_sender_id``
    比对；``quoted_message_id`` 通常缺失，不能依赖它。
    """
    parts = content.get("parts")
    if not isinstance(parts, list):
        return False
    return any(
        isinstance(part, dict)
        and part.get("type") == "quote"
        and part.get("quoted_sender_id") == agent_id
        for part in parts
    )


def to_produce_command(
    pending: PendingMessage,
    *,
    config: AutoReplyConfig,
) -> ProduceResponseCommand:
    """一条未决策的入站消息 → 一次回复请求。

    渠道侧已经完成格式转换（``mentions`` 里带 Agent 的 channel_user_id、
    ``quote`` 段带被引用者），这里**只读契约字段**，不读 ``ext``：
    契约明确写了 ext 仅供排障，核心逻辑不得依赖它。
    """
    agent_id = config.agent_channel_user_id
    is_direct = pending.conversation_kind is ConversationKind.DIRECT
    return ProduceResponseCommand(
        tenant_id=pending.tenant_id,
        workspace_id=pending.workspace_id,
        conversation_id=pending.conversation_id,
        channel_type=pending.channel_type,
        channel_instance_id=pending.channel_instance_id,
        message=IncomingMessage(
            message_id=pending.message_id,
            sender_channel_user_id=pending.sender_channel_user_id,
            occurred_at=pending.occurred_at,
        ),
        signal=ParticipationSignal(
            message_id=pending.message_id,
            occurred_at=pending.occurred_at,
            text=_text_of(pending.content),
            is_direct_message=is_direct,
            mentioned=_mentions(pending.content, agent_id),
            replies_to_agent=_quotes_agent(pending.content, agent_id),
        ),
        stable=StableBlocks(rules=config.rules, persona=config.persona),
    )


# ------------------------------------------------------------------- worker


class AutoReplyWorker:
    """轮询未决策消息并逐条走 ``ProduceResponseHandler``。

    **一条消息失败不标记为已处理**：``ProduceResponseHandler`` 只在真正
    完成决策后才写 ``chat_actions``，抛错时整笔事务回滚，消息会在下一轮
    重试。重试不会无限持续——超过 ``lookback_seconds`` 的消息自然不再被扫到，
    这也顺带避免"三天前的消息今天突然被回"。
    """

    def __init__(
        self,
        *,
        source: PendingMessageQuery,
        produce: ProduceResponseHandler,
        clock: Clock,
        config: AutoReplyConfig,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._source = source
        self._produce = produce
        self._clock = clock
        self._config = config
        self._sleep: Callable[[float], Awaitable[None]] = sleep or asyncio.sleep
        # 非加密随机是刻意的：拟人延迟需要"可复现的不均匀"，密码学安全的
        # 随机数分布过于均匀，反而不像人。S311 在此不适用。
        self._random = random.Random(config.random_seed)  # noqa: S311

    async def run_once(self) -> AutoReplyTick:
        now = self._clock.now()
        pending = await self._source.find_pending(
            since=now - timedelta(seconds=self._config.lookback_seconds),
            exclude_sender=self._config.agent_channel_user_id,
            limit=self._config.batch_limit,
        )
        if not pending:
            return AutoReplyTick()

        # 一次只处理最早的一条：并发决定会让多条回复同时涌向通道，
        # 那正是风控最敏感的模式。
        item = pending[0]

        # 拟人延迟必须在**决定之前**：真人看到消息先读完再想，不是立刻回复。
        # 这条延迟比打字延迟更能消除机器指纹——因为它打散的是"回应时机"，
        # 而机器在这个维度上是稳定的 2~3 秒。
        await self._think_delay()

        result = await self._produce.handle(to_produce_command(item, config=self._config))
        if isinstance(result, Err):
            return AutoReplyTick(
                scanned=len(pending),
                message_id=item.message_id,
                error=result.error.code,
            )
        return AutoReplyTick(
            scanned=len(pending),
            message_id=item.message_id,
            replied=result.value.sendable,
            reason_code=reason_code(result.value.outcome),
        )

    async def _think_delay(self) -> None:
        low, high = self._config.think_delay_seconds
        if high <= 0:
            return
        seconds = self._random.uniform(low, high)
        if seconds > 0:
            await self._sleep(seconds)

    async def run_forever(
        self,
        *,
        interval_seconds: float,
        stop: asyncio.Event | None = None,
    ) -> None:
        log = structlog.get_logger(__name__)
        while stop is None or not stop.is_set():
            try:
                tick = await self.run_once()
            except Exception:
                log.exception("auto_reply.tick_failed")
            else:
                if tick.error:
                    log.warning(
                        "auto_reply.produce_failed",
                        message_id=tick.message_id,
                        error=tick.error,
                    )
                elif tick.message_id is not None:
                    log.info(
                        "auto_reply.decided",
                        message_id=tick.message_id,
                        replied=tick.replied,
                        reason_code=tick.reason_code,
                    )
            await _wait_or_stop(interval_seconds, stop)
        log.info("auto_reply.stopped")


async def _wait_or_stop(seconds: float, stop: asyncio.Event | None) -> None:
    """等待，但可被 ``stop`` 提前唤醒，避免关停时要等满一个轮询周期。"""
    if stop is None:
        await asyncio.sleep(seconds)
        return
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)
