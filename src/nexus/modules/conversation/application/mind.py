"""心智状态的应用层：加载、渲染、演化、反思。

领域层（``domain/mind.py``）只负责"状态怎么变"；这里负责"状态从哪来、变成
什么字、什么时候存"。**IO 全在这一层**，所以领域层可以拿去重放。

有一个贯穿全文件的约束：**注入给模型的永远是描述，不是数字**。
"valence=0.25" 模型没有体感，"心情不错"它有。同时数字会让模型有机会
把它复述出来——"我的耐心值现在是 0.3" 这种话一出现，拟人化就全没了。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import structlog

from nexus.modules.conversation.application.ports import (
    ConversationUnitOfWork,
    HistoryMessage,
    MindContext,
)
from nexus.modules.conversation.domain.mind import (
    REFLECTION_MAX_PER_ROUND,
    Appraisal,
    Mood,
    Reflection,
    ReflectionGate,
    ReflectionScope,
    Relationship,
    TimeBand,
    clean_insights,
    feel,
    settle,
    time_band,
)
from nexus.shared.application.clock import Clock
from nexus.shared.application.llm import (
    LlmCallError,
    LlmMessage,
    LlmProvider,
    LlmRequest,
    LlmRole,
)
from nexus.shared.application.result import Err, Ok, Result
from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import DomainError, LlmUnavailableError

logger = structlog.get_logger(__name__)

#: 注入几条反思。多了会挤占"最近对话"，而最近对话永远更重要。
REFLECTION_INJECT_LIMIT = 3
#: 反思输入的对话条数上限。
REFLECTION_INPUT_LIMIT = 40

_BAND_PHRASES: dict[TimeBand, str] = {
    TimeBand.LATE_NIGHT: "现在是深夜",
    TimeBand.MORNING: "现在是早上",
    TimeBand.AFTERNOON: "现在是下午",
    TimeBand.EVENING: "现在是晚上",
}

_REFLECTION_PROMPT = """你在读自己和一个人最近的聊天记录，试着在心里总结一下这个人。

只输出 JSON：{{"insights": ["...", "..."]}}

要求：
- 每条是一句**关于这个人**的判断，不超过 {max_chars} 字，例如「他最近工作压力挺大」
  「聊到游戏会明显话多」「不太喜欢被叫全名」。
- 最多 {max_count} 条。**宁可只给一条，也不要凑数**。没有值得说的就返回空数组。
- 只写你**从聊天里看出来的**，不要写"用户""对话""数据"这类词，
  不要提模型、AI、助手、prompt。
- 不要复述具体句子，要写判断。
- 不要写手机号、地址、身份证这类具体信息。

已经想过的事（不要重复，除非你的看法变了）：
{existing}

最近的聊天：
{transcript}
"""


@dataclass(frozen=True, kw_only=True)
class MindConfig(ValueObject):
    """心智状态开关与身份。

    ``enabled`` 是**真正的总开关**：关掉之后既不加载也不注入，回复与
    引入这套机制之前逐字节一致。留这个开关不是为了"以后可能关"，
    而是为了让"回复变差"时能一次变量定位到是不是它。
    """

    enabled: bool = True
    agent_id: str = "self"
    utc_offset_hours: float = 8.0


@dataclass(frozen=True, kw_only=True)
class MindSnapshot(ValueObject):
    """某一刻"她的状态"。纯数据，可断言、可比较。"""

    band: TimeBand
    mood: Mood
    relationship: Relationship | None = None
    reflections: tuple[Reflection, ...] = ()
    silence: timedelta | None = None

    def render(self) -> str:
        """渲染成给模型看的一段话。空串表示"没什么好说的"，调用方据此省略整段。"""
        lines = [f"{_BAND_PHRASES[self.band]}，你{self.mood.explain()}。"]
        if self.relationship is not None:
            lines.append(f"对你正在说话的人：{self.relationship.explain()}。")
        hint = _silence_hint(self.silence)
        if hint:
            lines.append(hint)
        if self.reflections:
            # 这句标注不能省。没有它，模型会把"我觉得他最近很累"当成记忆里的事实，
            # 然后有一天对着用户说"你最近不是很累吗"，而对方从没说过。
            lines.append(
                "下面这些是你自己私下琢磨出来的（**你的猜测，不是他告诉你的**，别当成事实引用）："
            )
            lines.extend(f"- {item.insight}" for item in self.reflections)
        return "\n".join(lines)


def _silence_hint(silence: timedelta | None) -> str:
    """把"多久没说话"转成人话。

    刻意分档而不是报分钟数：给模型精确的 "7 小时 23 分"，它就会原样说出来
    （"我们七小时二十三分没聊了"），那是典型的机器腔。
    """
    if silence is None:
        return ""
    if silence < timedelta(hours=1):
        return ""
    if silence < timedelta(hours=6):
        return "刚有一会儿没说话。"
    if silence < timedelta(days=1):
        return "今天还没怎么聊。"
    if silence < timedelta(days=7):
        return "有几天没说话了。"
    return "你们很久没聊过了。"


class MindService:
    """加载与演化。**不做缓存**——一轮一次库读，比缓存放脏值的风险便宜。"""

    def __init__(self, config: MindConfig | None = None) -> None:
        self._config = config or MindConfig()

    @property
    def config(self) -> MindConfig:
        return self._config

    async def load(
        self, uow: MindContext, *, channel_user_id: str | None, now: datetime
    ) -> MindSnapshot:
        band = time_band(now, utc_offset_hours=self._config.utc_offset_hours)
        if not self._config.enabled:
            return MindSnapshot(band=band, mood=Mood.baseline(band))

        stored = await uow.mind.load_mood(self._config.agent_id)
        if stored is None:
            mood = Mood.baseline(band)
        else:
            previous, evolved_at = stored
            # 先让它朝基线走，再看这一轮发生了什么。**顺序不能反**：
            # 反过来会把三小时前那次不愉快也按"刚刚"算进去。
            mood = settle(previous, elapsed=now - evolved_at, band=band)

        relationship: Relationship | None = None
        reflections: tuple[Reflection, ...] = ()
        silence: timedelta | None = None
        if channel_user_id:
            relationship = await uow.mind.load_relationship(
                agent_id=self._config.agent_id, channel_user_id=channel_user_id
            )
            if relationship is not None:
                silence = (
                    now - relationship.last_interaction_at
                    if relationship.last_interaction_at is not None
                    else None
                )
                relationship = relationship.settle(now=now)
            found = await uow.reflections.recent(
                agent_id=self._config.agent_id,
                subject_id=channel_user_id,
                limit=REFLECTION_INJECT_LIMIT,
            )
            reflections = tuple(found)

        return MindSnapshot(
            band=band,
            mood=mood,
            relationship=relationship,
            reflections=reflections,
            silence=silence,
        )

    async def observe(
        self,
        uow: MindContext,
        *,
        channel_user_id: str | None,
        appraisal: Appraisal,
        now: datetime,
        snapshot: MindSnapshot | None = None,
        spoke: bool = True,
    ) -> None:
        """把这一轮的评价落到状态上。**必须在回复已经入 outbox 之后调用**。

        顺序是有意的：状态写失败绝不能让人收不到回复。它是"锦上添花"，
        而回复是主链路。

        ``spoke=False`` 时只动心情、不动关系：**"她读了"不等于"聊上了"**。
        群里绝大多数消息她都不说话；若把"看见"也算一次互动，一周之内
        每个群友都会变成"很熟"，而那正是"她对谁都一样热情"的另一种写法。
        """
        if not self._config.enabled:
            return
        band = time_band(now, utc_offset_hours=self._config.utc_offset_hours)
        current = snapshot.mood if snapshot is not None else Mood.baseline(band)
        await uow.mind.save_mood(self._config.agent_id, feel(current, appraisal), now=now)

        if not channel_user_id or not spoke:
            return
        stored = snapshot.relationship if snapshot is not None else None
        base = stored if stored is not None else Relationship()
        await uow.mind.save_relationship(
            agent_id=self._config.agent_id,
            channel_user_id=channel_user_id,
            relationship=base.after_interaction(appraisal=appraisal, now=now),
            now=now,
        )


@dataclass(frozen=True, kw_only=True)
class ReflectionConfig(ValueObject):
    model: str = "deepseek-flash"
    temperature: float = 0.6
    max_output_tokens: int = 400


class ReflectionWriter:
    """定时反思：让她自己琢磨对方是个什么人。

    **只在私聊里跑**。群聊里一段对话有七八个人，从混在一起的记录里
    总结"这个人"必然张冠李戴，而错的关系判断会直接进 prompt 影响所有回复。
    宁可只在信息干净的地方做，也不要在脏数据上做全套。
    """

    def __init__(
        self,
        llm: LlmProvider,
        clock: Clock,
        *,
        agent_id: str,
        utc_offset_hours: float = 8.0,
        config: ReflectionConfig | None = None,
    ) -> None:
        self._llm = llm
        self._clock = clock
        self._agent_id = agent_id
        self._utc_offset_hours = utc_offset_hours
        self._config = config or ReflectionConfig()

    async def maybe_reflect(
        self,
        uow: MindContext,
        *,
        conversation_id: str,
        channel_user_id: str | None,
        recent: Sequence[HistoryMessage],
        transcript: str,
        now: datetime,
    ) -> Result[int, DomainError]:
        """条件不满足时返回 ``Ok(0)``——**不是错误**，是"现在还不用想"。"""
        if not channel_user_id or not transcript.strip():
            return Ok(0)

        last_at = await uow.reflections.last_created_at(
            agent_id=self._agent_id, subject_id=channel_user_id
        )
        since = last_at or (now - timedelta(days=1))
        # "今天"按本地时区算。用 UTC 的 00:00 会让配额在早上八点被重置一次，
        # 表现是"同一天里能反思六次"。
        shift = timedelta(hours=self._utc_offset_hours)
        today_start = (now + shift).replace(hour=0, minute=0, second=0, microsecond=0) - shift
        today_count = await uow.reflections.count_since(agent_id=self._agent_id, since=today_start)
        new_messages = sum(1 for item in recent if item.occurred_at >= since)
        gate = ReflectionGate(
            now=now, last_at=last_at, today_count=today_count, new_messages=new_messages
        )
        if not gate.due():
            return Ok(0)

        existing = await uow.reflections.recent(
            agent_id=self._agent_id, subject_id=channel_user_id, limit=REFLECTION_INJECT_LIMIT
        )
        prompt = _REFLECTION_PROMPT.format(
            max_chars=60,
            max_count=REFLECTION_MAX_PER_ROUND,
            existing="\n".join(f"- {item.insight}" for item in existing) or "（还没有）",
            transcript=transcript,
        )
        try:
            response = await self._llm.complete(
                LlmRequest(
                    model=self._config.model,
                    messages=(
                        LlmMessage(
                            role=LlmRole.SYSTEM,
                            content="你在安静地回想刚才的对话，没有人看着你。",
                        ),
                        LlmMessage(role=LlmRole.USER, content=prompt),
                    ),
                    temperature=self._config.temperature,
                    max_output_tokens=self._config.max_output_tokens,
                    json_mode=True,
                )
            )
        except LlmCallError as exc:
            # 反思失败**绝不影响回复**。它是后台动作，下一轮还会再来。
            return Err(
                LlmUnavailableError("反思调用失败", detail=str(exc), retryable=exc.retryable)
            )

        insights = clean_insights(_parse_insights(response.text))
        for insight in insights:
            await uow.reflections.add(
                Reflection(
                    insight=insight,
                    confidence=0.5,
                    created_at=now,
                    scope=ReflectionScope.PERSON,
                ),
                agent_id=self._agent_id,
                subject_id=channel_user_id,
                conversation_id=conversation_id,
            )
        return Ok(len(insights))


def _parse_insights(raw: str) -> object:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload.get("insights")


class ReflectionRunner:
    """给后台反思包一层事务。

    **为什么不塞进 ``ProduceResponseHandler``**：那条路径已经在一个事务里，
    而反思是一次额外的模型调用（几秒）。放进同一个事务会把这个会话的
    写锁一直占着，下一轮 worker 直接堵在这上面。反思自己开自己的事务，
    失败就是失败，跟已经发出去的回复毫无关系。
    """

    def __init__(
        self,
        uow_factory: Callable[[], ConversationUnitOfWork],
        writer: ReflectionWriter,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._writer = writer
        self._clock = clock

    async def run(
        self,
        *,
        conversation_id: str,
        channel_user_id: str | None,
        recent: Sequence[HistoryMessage],
        transcript: str,
    ) -> int:
        """返回新增的反思条数。**任何异常都吞掉**——它是后台动作。"""
        now = self._clock.now()
        try:
            async with self._uow_factory() as uow:
                result = await self._writer.maybe_reflect(
                    uow,
                    conversation_id=conversation_id,
                    channel_user_id=channel_user_id,
                    recent=recent,
                    transcript=transcript,
                    now=now,
                )
                if isinstance(result, Ok) and result.value:
                    await uow.commit()
                    return result.value
                return 0
        except Exception:
            logger.warning("reflection_failed", conversation_id=conversation_id, exc_info=True)
            return 0
