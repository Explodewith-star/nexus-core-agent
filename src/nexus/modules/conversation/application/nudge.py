"""拍一拍的回应策略（第二阶段）。

拍一拍是**高频、低信息量、明确指向她**的社交动作。真人被拍会「哎」一声、
会摸回去、会在被烦到的时候开玩笑拒收——但不会每次都认真地回一段话。

三条设计约束：

1. **不烧模型**。它是零点几秒的轻动作，为它每次调一次模型既贵又慢，
   而且模型生成的"回应拍一拍"必然冗长。用模板池。
2. **额度必须落库**。放内存里通道一重启就归零，同一个人能在重连后无限拍。
   额度还要跨会话共享（在 A 群拍和在 B 群拍算同一个人）。
3. **忽略的是"拍"这个动作，不是"这个人说的话"。** 被限额压掉的那次拍，
   紧接着跟的文字消息仍然照常走完整决策——否则就成了"这个人被拉黑"。
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from nexus.modules.conversation.application.ports import ConversationUnitOfWork
from nexus.shared.application.clock import Clock
from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.time import local_day_start

#: 同一个人在这个窗口内只回应一次。
NUDGE_COOLDOWN = timedelta(minutes=5)
NUDGE_MAX_AGE = timedelta(minutes=2)
#: 全局每天最多回应多少次。**这是风控闸**，不是体验参数。
NUDGE_DAILY_CAP = 30
#: 同一个人在这个窗口内被拍到这么多次，就转为"玩笑式拒收"。
NUDGE_DECLINE_THRESHOLD = 3
NUDGE_DECLINE_WINDOW = timedelta(minutes=30)

#: 正常回应。
#:
#: **刻意去钱化**：需求原稿里有"下次拍我之前要收费"这类说法，含交易隐喻。
#: 群里有被截图传播的风险，也可能被理解成诱导付费。下面这些都保留了同样的
#: 俏皮感，但没有合规尾巴。
NUDGE_REPLIES: tuple[str, ...] = (
    "哎，我在这儿呢",
    "尾巴被你拍到了",
    "再拍我就把尾巴藏起来",
    "你再拍，我就当你在叫我起床了",
    "拍这么勤，是有什么话想说吗",
    "拍我干嘛，想我了？",
    "听到了，小鲸鱼上线",
)

#: 被拍太多次之后的"玩笑式拒收"。
NUDGE_DECLINES: tuple[str, ...] = (
    "手不酸吗，歇会儿",
    "再拍尾巴就不给摸了",
    "你再这样我要生气了，真的（并没有）",
    "尾巴都快被你拍成螺旋桨了",
    "知道了知道了，我在呢，别拍了",
)


class NudgeVerdict(StrEnum):
    """这次拍一拍怎么处理。"""

    REPLY = "reply"  # 正常回一句
    DECLINE = "decline"  # 拍太多次了，玩笑式拒收
    THROTTLED = "throttled"  # 刚回过，这次忽略（不发声）
    DAILY_CAP = "daily_cap"  # 日额度用尽，忽略（不发声）
    STONEWALLED = "stonewalled"  # 她正在冷落这个人，不回应拍一拍


@dataclass(frozen=True, kw_only=True)
class NudgeDecision(ValueObject):
    verdict: NudgeVerdict
    text: str = ""
    """要发出去的话。``THROTTLED`` / ``DAILY_CAP`` 时为空——那两种是真沉默。"""

    responded: bool = False
    declined: bool = False


@dataclass(frozen=True, kw_only=True)
class NudgeConfig(ValueObject):
    cooldown: timedelta = NUDGE_COOLDOWN
    daily_cap: int = NUDGE_DAILY_CAP
    decline_threshold: int = NUDGE_DECLINE_THRESHOLD
    decline_window: timedelta = NUDGE_DECLINE_WINDOW
    #: "一天 30 次"按本地日算。用 UTC 午夜的话额度会在早上八点重置一次，
    #: 表现是"同一天能拍她六十次"。
    utc_offset_hours: float = 8.0
    seed: int = 20261101


class NudgeResponder:
    """读额度 → 决定怎么说 → 记账。**自己开事务**，不参与回复那条链路。"""

    def __init__(
        self,
        uow_factory: Callable[[], ConversationUnitOfWork],
        clock: Clock,
        config: NudgeConfig | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._config = config or NudgeConfig()
        # 非加密随机是刻意的：模板选择只需要"不均匀"，密码学随机反而不必要。
        self._random = random.Random(self._config.seed)  # noqa: S311

    async def decide(
        self,
        *,
        agent_id: str,
        channel_user_id: str,
        conversation_id: str,
        now: datetime | None = None,
    ) -> NudgeDecision:
        moment = now or self._clock.now()
        try:
            async with self._uow_factory() as uow:
                decision = await self._decide_in(uow, agent_id, channel_user_id, moment)
                if decision.verdict in {
                    NudgeVerdict.THROTTLED,
                    NudgeVerdict.DAILY_CAP,
                    NudgeVerdict.STONEWALLED,
                }:
                    # 忽略也要留痕：否则"她为什么不理我的拍"永远查不出来。
                    await uow.nudges.record(
                        agent_id=agent_id,
                        channel_user_id=channel_user_id,
                        conversation_id=conversation_id,
                        responded=False,
                        declined=False,
                        occurred_at=moment,
                    )
                else:
                    await uow.nudges.record(
                        agent_id=agent_id,
                        channel_user_id=channel_user_id,
                        conversation_id=conversation_id,
                        responded=True,
                        declined=decision.verdict is NudgeVerdict.DECLINE,
                        occurred_at=moment,
                    )
                await uow.commit()
                return decision
        except Exception:
            # 记账失败时不发声：宁可少回一次拍，也不要为它冒险。
            return NudgeDecision(verdict=NudgeVerdict.THROTTLED)

    async def _decide_in(
        self,
        uow: ConversationUnitOfWork,
        agent_id: str,
        channel_user_id: str,
        now: datetime,
    ) -> NudgeDecision:
        config = self._config
        # 0. 冷落中：她说了"暂时不想理他"，就不该因为被拍一下立刻冒出可爱回复。
        #    那会让人格看起来不一致，而且正好是"越哄越来劲"的负向激励。
        relationship = await uow.mind.load_relationship(
            agent_id=agent_id, channel_user_id=channel_user_id
        )
        if relationship is not None and relationship.is_stonewalling(now=now):
            return NudgeDecision(verdict=NudgeVerdict.STONEWALLED)

        recent = await uow.nudges.recent_user_nudges(
            agent_id=agent_id,
            channel_user_id=channel_user_id,
            since=now - max(config.cooldown, config.decline_window),
        )
        # 1. 冷却：刚回过他，这次忽略。
        if any(
            responded and now - occurred_at <= config.cooldown for occurred_at, responded in recent
        ):
            return NudgeDecision(verdict=NudgeVerdict.THROTTLED)

        # 2. 日额度：这是风控闸，排在被烦到之前——先保账号，再讲人情。
        today = await uow.nudges.count_unit(
            agent_id=agent_id, since=_day_start(now, config.utc_offset_hours)
        )
        if today >= config.daily_cap:
            return NudgeDecision(verdict=NudgeVerdict.DAILY_CAP)

        # 3. 被同一个人连着拍太多次 → 玩笑式拒收。
        declines = sum(
            1
            for occurred_at, responded in recent
            if responded and now - occurred_at <= config.decline_window
        )
        if declines >= config.decline_threshold:
            return NudgeDecision(
                verdict=NudgeVerdict.DECLINE,
                text=self._random.choice(NUDGE_DECLINES),
                responded=True,
                declined=True,
            )

        return NudgeDecision(
            verdict=NudgeVerdict.REPLY,
            text=self._random.choice(NUDGE_REPLIES),
            responded=True,
        )


def _day_start(now: datetime, utc_offset_hours: float) -> datetime:
    return local_day_start(now, utc_offset_hours=utc_offset_hours)
