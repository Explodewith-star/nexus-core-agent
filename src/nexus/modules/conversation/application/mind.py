"""心智状态的应用层：加载、渲染、演化、反思（M1–M11）。

领域层（``domain/mind.py``）只负责"状态怎么变"；这里负责"状态从哪来、变成
什么字、什么时候存"。**IO 全在这一层**，所以领域层可以拿去重放。

有两条贯穿全文件的约束：

1. **注入给模型的永远是描述，不是数字。** "valence=0.25" 模型没有体感，
   "心情不错"它有；而且数字会让模型有机会复述出来——"我的耐心值现在是 0.3"
   这种话一出现，拟人化就全没了。
2. **负面情绪必须翻译成社交动作，不能翻译成冷场。** 第二阶段的核心改动：
   注入的不再只是"你很不耐烦"，而是"你很不耐烦，**所以你会阴阳一句过去**"。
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
    MoodState,
    PersonMessageQuery,
)
from nexus.modules.conversation.domain.mind import (
    COPING_GUIDANCE,
    REFLECTION_MAX_PER_ROUND,
    Appraisal,
    CopingStyle,
    Habituation,
    Mood,
    Reflection,
    ReflectionGate,
    ReflectionScope,
    Relationship,
    TimeBand,
    absorb,
    clean_insights,
    count_hostility,
    decide_coping,
    settle,
    severity,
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
from nexus.shared.domain.time import local_day_start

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
    allow_untracked_reflections: bool = True


@dataclass(frozen=True, kw_only=True)
class MindSnapshot(ValueObject):
    """某一刻"她的状态"。纯数据，可断言、可比较。"""

    band: TimeBand
    mood: Mood
    relationship: Relationship | None = None
    reflections: tuple[Reflection, ...] = ()
    silence: timedelta | None = None
    coping: CopingStyle = CopingStyle.WARM
    severity: float = 0.0
    stonewalled: bool = False
    #: 关系那句人话在 ``load`` 里算好（``explain`` 需要 ``now``）。
    relationship_note: str = ""

    @property
    def source_message_ids(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                {source_id for item in self.reflections for source_id in item.source_message_ids}
            )
        )

    def render(self) -> str:
        """渲染成给模型看的一段话。空串表示"没什么好说的"，调用方据此省略整段。"""
        lines = [f"{_BAND_PHRASES[self.band]}，你{self.mood.explain()}。"]
        if self.relationship_note:
            lines.append(f"对你正在说话的人：{self.relationship_note}。")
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
        guidance = _coping_guidance(self.coping, self.stonewalled)
        if guidance:
            lines.append(guidance)
        return "\n".join(lines)


def _coping_guidance(style: CopingStyle, stonewalled: bool) -> str:
    """把表达策略翻成给模型的明确指令。

    **这一段是第二阶段最重要的产物。** 第一阶段只注入状态（"很不耐烦"），
    模型拿到之后的默认动作是"变短变硬"，于是用户看到的是氛围冰点。
    这里把"烦了该怎么表现"直接写出来，并且**明确禁止用冷场表达情绪**。
    """
    if stonewalled:
        return COPING_GUIDANCE[CopingStyle.STONEWALL]
    base = COPING_GUIDANCE.get(style, "")
    if not base:
        return ""
    return f"你现在的表达方式：{base}"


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
        self,
        uow: MindContext,
        *,
        channel_user_id: str | None,
        now: datetime,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
        text: str | None = None,
        include_reflections: bool = True,
        relationship_override: Relationship | None = None,
        reflections_override: tuple[Reflection, ...] | None = None,
    ) -> MindSnapshot:
        band = time_band(now, utc_offset_hours=self._config.utc_offset_hours)
        if not self._config.enabled:
            return MindSnapshot(band=band, mood=Mood.baseline(band))

        stored = await uow.mind.load_mood(self._config.agent_id)
        if stored is None:
            mood = Mood.baseline(band)
        else:
            # 先让它朝基线走，再看这一轮发生了什么。**顺序不能反**：
            # 反过来会把三小时前那次不愉快也按"刚刚"算进去。
            mood = settle(stored.mood, elapsed=now - stored.evolved_at, band=band)

        relationship: Relationship | None = None
        relationship_note = ""
        reflections: tuple[Reflection, ...] = ()
        silence: timedelta | None = None
        if channel_user_id:
            relationship = relationship_override or await uow.mind.load_relationship(
                agent_id=self._config.agent_id, channel_user_id=channel_user_id
            )
            if relationship is not None:
                silence = (
                    now - relationship.last_interaction_at
                    if relationship.last_interaction_at is not None
                    else None
                )
                relationship = relationship.settle(now=now)
                relationship_note = relationship.explain(now=now)
            if include_reflections and reflections_override is not None:
                reflections = reflections_override
            elif include_reflections:
                # **群里不注入反思**：反思是对一个人的私密判断，在群里说出来
                # 就是把私聊内容泄露给第三方。知识体现在私聊；群里靠关系状态
                # （熟悉度、态度）体现——那是不会被念出来的东西。
                found = await uow.reflections.recent(
                    agent_id=self._config.agent_id,
                    subject_id=channel_user_id,
                    limit=REFLECTION_INJECT_LIMIT,
                    require_sources=not self._config.allow_untracked_reflections,
                    tenant_id=tenant_id,
                    channel_type=channel_type,
                    channel_instance_id=channel_instance_id,
                )
                reflections = tuple(found)

        attitude = relationship.attitude if relationship is not None else 0.0
        severity_value = severity(attitude=attitude, mood_valence=mood.valence)
        coping = decide_coping(
            severity_value=severity_value,
            patience=mood.patience,
            hostility=count_hostility(text),
        )
        return MindSnapshot(
            band=band,
            mood=mood,
            relationship=relationship,
            reflections=reflections,
            silence=silence,
            coping=coping,
            severity=severity_value,
            stonewalled=(
                relationship.is_stonewalling(now=now) if relationship is not None else False
            ),
            relationship_note=relationship_note,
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
        text: str | None = None,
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
        base_mood = snapshot.mood if snapshot is not None else Mood.baseline(band)
        prior = await uow.mind.load_mood(self._config.agent_id)
        habituation = (prior.habituation if prior is not None else Habituation()).after(
            appraisal, now=now
        )
        await uow.mind.save_mood(
            self._config.agent_id,
            MoodState(
                mood=absorb(base_mood, appraisal, band=band, habituation=habituation),
                evolved_at=now,
                habituation=habituation,
            ),
            now=now,
        )

        if not channel_user_id or not spoke:
            return
        hostile = count_hostility(text) >= 2
        stored = snapshot.relationship if snapshot is not None else None
        base = stored if stored is not None else Relationship()
        await uow.mind.save_relationship(
            agent_id=self._config.agent_id,
            channel_user_id=channel_user_id,
            relationship=base.after_interaction(appraisal=appraisal, now=now, hostile=hostile),
            now=now,
        )


@dataclass(frozen=True, kw_only=True)
class ReflectionConfig(ValueObject):
    model: str = "deepseek-flash"
    temperature: float = 0.6
    max_output_tokens: int = 400


class ReflectionWriter:
    """定时反思：让她自己琢磨对方是个什么人。

    **第二阶段的重要改动：反思的输入是"这个人跨所有会话的发言"。**
    用户明确要求"在 A 群认识的人，B 群和私聊都该记得"。
    ``relationship_states`` 本来就按人存，但反思以前只在私聊生成，
    于是群里认识的人永远没有"她对他的判断"——记忆共享这件事只做了一半。

    **但注入仍然只在私聊**：反思是对一个人的私密判断，在群里说出来
    就是把私聊内容泄露给第三方。知识体现在私聊；群里则通过关系状态
    （熟悉度、态度）体现——那是不会被念出来的东西。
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
        today_start = local_day_start(now, utc_offset_hours=self._utc_offset_hours)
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
            source_message_ids = tuple(
                sorted(
                    {
                        item.message_id
                        for item in recent
                        if item.sender_channel_user_id != self._agent_id
                    }
                )
            )
            await uow.reflections.add(
                Reflection(
                    insight=insight,
                    confidence=0.5,
                    created_at=now,
                    scope=ReflectionScope.PERSON,
                    source_message_ids=source_message_ids,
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

    **跨会话**：注入了 ``person_messages`` 就优先用"这个人跨所有会话的发言"
    作为反思输入——用户明确要求"在 A 群认识的人，B 群和私聊都该记得"。
    没注入时退回用当前会话的历史（单测与降级路径）。
    """

    def __init__(
        self,
        uow_factory: Callable[[], ConversationUnitOfWork],
        writer: ReflectionWriter,
        clock: Clock,
        *,
        person_messages: PersonMessageQuery | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._writer = writer
        self._clock = clock
        self._person_messages = person_messages

    async def run(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str | None,
        agent_id: str,
        recent: Sequence[HistoryMessage],
        transcript: str,
        raise_on_failure: bool = False,
    ) -> int:
        """Return inserted insights; durable enhancement workers can request propagation."""
        now = self._clock.now()
        try:
            if self._person_messages is not None and channel_user_id:
                collected = await self._person_messages.recent_by_person(
                    tenant_id=tenant_id,
                    channel_type=channel_type,
                    channel_instance_id=channel_instance_id,
                    channel_user_id=channel_user_id,
                    exclude_sender=agent_id,
                    limit=REFLECTION_INPUT_LIMIT,
                )
                if collected:
                    recent = collected
                    transcript = render_person_transcript(collected, agent_id=agent_id)
            async with self._uow_factory() as uow:
                result = await self._writer.maybe_reflect(
                    uow,
                    conversation_id=conversation_id,
                    channel_user_id=channel_user_id,
                    recent=recent,
                    transcript=transcript,
                    now=now,
                )
                if isinstance(result, Err):
                    if raise_on_failure:
                        raise result.error
                    return 0
                if isinstance(result, Ok) and result.value:
                    await uow.commit()
                    return result.value
                return 0
        except Exception:
            logger.warning("reflection_failed", conversation_id=conversation_id, exc_info=True)
            if raise_on_failure:
                raise
            return 0


def render_person_transcript(messages: Sequence[HistoryMessage], *, agent_id: str) -> str:
    """把跨会话的发言拼成反思输入。

    **不标会话**：标了（"在群 A 说…"）会诱导模型总结出"他在不同群里表现不同"
    这类它没有能力判断的结论；只按时间排，让它读成一整段连续的相处。
    """
    lines: list[str] = []
    for item in sorted(messages, key=lambda m: m.occurred_at):
        text = _message_text(item)
        if not text:
            continue
        who = "我" if item.sender_channel_user_id == agent_id else "他"
        lines.append(f"{who}: {text}")
    return "\n".join(lines)


def _message_text(item: HistoryMessage) -> str:
    parts = item.content.get("parts")
    if not isinstance(parts, list):
        return ""
    collected = [
        str(part.get("text") or "").strip()
        for part in parts
        if isinstance(part, dict) and part.get("type") == "text"
    ]
    return " ".join(piece for piece in collected if piece)
