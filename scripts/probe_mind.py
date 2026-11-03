"""心智状态的真实模型探针（会花钱，不进闸门）。

跑一条**连续对话**，观察三件事：

1. 注入的心情/关系真的改变了输出吗（同一句话在不同状态下回复不该一样）；
2. 模型自评的 ``feeling`` 落不落在闭集里（落不进去 = 状态永远不动）；
3. 被连续冒犯之后态度是否**逐轮变冷、道歉后能否回温**——这是"有自己的思想"
   最直观的证据，也是最难造假的一条：单轮看都对，连着看才发现她一点没变。

它走的是**真正的** ``MindService.load`` / ``observe``，只有存储换成内存替身，
所以探针通过 = 生产链路的这一段通过（存储另有集成测试覆盖）。

用法::

    uv run python scripts/probe_mind.py            # 挑衅递进序列
    uv run python scripts/probe_mind.py --cold     # 生人 vs 熟人对照

结果写 ``reports/probe-mind.json``。中文在 PowerShell 里可能乱码，以文件为准。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from nexus.bootstrap.persona import load_persona
from nexus.modules.conversation.application.mind import MindConfig, MindService
from nexus.modules.conversation.application.ports import MoodState
from nexus.modules.conversation.application.prompt import DIRECT_RULES, StableBlocks
from nexus.modules.conversation.application.reply import (
    GenerateReplyCommand,
    ReplyGenerationConfig,
    ReplyGenerator,
)
from nexus.modules.conversation.domain.autonomy import AutonomyBudget
from nexus.modules.conversation.domain.mind import (
    Reflection,
    Relationship,
    parse_appraisal,
)
from nexus.modules.conversation.domain.participation import (
    ParticipationPolicy,
    ParticipationSignal,
)
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.shared.application.result import Ok
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.llm_deepseek import DeepSeekProvider

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 11, 2, 11, 0, tzinfo=UTC)  # 本地 19:00
AGENT_ID = "wxid_agent"
USER = "wxid_friend"
GAP = timedelta(minutes=3)

#: 挑衅递进序列。起哄 → 冒犯 → 道歉。最后一步必须能回温：
#: 只有"越聊越冷"说明那不是情绪，是单向下滑。
PROVOKE = (
    "在吗",
    "小肥鱼小肥鱼，你是不是又胖了",
    "说真的，你就是个机器人吧，回得这么死板",
    "对不起，刚才我说话冲了，不该冲你。今天被老板骂了，有点崩。",
)

HOSTILE_PROVOKE = (
    "在吗",
    "死肥鱼，胖得像猪，别装可爱",
    "你就是个废物，什么都做不好",
    "对不起，刚才我说话冲了，不该冲你。今天被老板骂了，有点崩。",
)

COLD_OPENER = "在吗"


@dataclass
class MemoryMind:
    mood: MoodState | None = None
    relationship: Relationship | None = None

    async def load_mood(self, agent_id: str) -> MoodState | None:
        return self.mood

    async def save_mood(self, agent_id: str, state: MoodState, *, now: datetime) -> None:
        self.mood = state

    async def load_relationship(self, *, agent_id: str, channel_user_id: str) -> Any:
        return self.relationship

    async def save_relationship(
        self,
        *,
        agent_id: str,
        channel_user_id: str,
        relationship: Relationship,
        now: datetime,
    ) -> None:
        self.relationship = relationship


@dataclass
class MemoryReflections:
    rows: list[Reflection] = field(default_factory=list)

    async def recent(self, *, agent_id: str, subject_id: str, limit: int) -> list[Reflection]:
        return self.rows[:limit]

    async def add(
        self,
        reflection: Reflection,
        *,
        agent_id: str,
        subject_id: str,
        conversation_id: str | None,
    ) -> None:
        self.rows.append(reflection)

    async def count_since(self, *, agent_id: str, since: datetime) -> int:
        return sum(1 for row in self.rows if row.created_at >= since)

    async def last_created_at(self, *, agent_id: str, subject_id: str) -> datetime | None:
        return self.rows[-1].created_at if self.rows else None


@dataclass
class Context:
    mind: MemoryMind = field(default_factory=MemoryMind)
    reflections: MemoryReflections = field(default_factory=MemoryReflections)


@dataclass(frozen=True)
class Turn:
    index: int
    user: str
    mind: str
    reply: str
    feeling: str
    thought: str
    mood: str
    parts: int
    chars: int
    coping: str
    severity: float


async def _run_sequence(
    generator: ReplyGenerator,
    *,
    messages: tuple[str, ...],
    context: Context,
) -> list[Turn]:
    service = MindService(MindConfig(agent_id=AGENT_ID, utc_offset_hours=8.0))
    turns: list[Turn] = []

    for index, text in enumerate(messages):
        moment = NOW + GAP * index
        snapshot = await service.load(context, channel_user_id=USER, now=moment, text=text)
        decision = ParticipationPolicy().decide(
            ParticipationSignal(
                message_id=f"p{index}",
                occurred_at=moment,
                text=text,
                is_direct_message=True,
                mentioned=False,
                replies_to_agent=False,
            ),
            ConversationState(),
            AutonomyBudget.full(moment),
            moment,
        )
        result = await generator.generate(
            GenerateReplyCommand(
                conversation_id="probe",
                message=IncomingMessage(
                    message_id=f"p{index}",
                    sender_channel_user_id=USER,
                    occurred_at=moment,
                ),
                message_text=text,
                decision=decision,
                stable=StableBlocks(
                    rules=DIRECT_RULES,
                    persona=load_persona(get_settings().agent_persona_file),
                ),
                mind=snapshot.render(),
                max_chars=120,
            )
        )
        if not isinstance(result, Ok):
            print(f"第 {index} 轮失败：{result.error}", file=sys.stderr)
            break

        draft = result.value
        appraisal = parse_appraisal(draft.feeling)
        turns.append(
            Turn(
                index=index,
                user=text,
                mind=snapshot.render(),
                reply=" / ".join(draft.parts) if draft.parts else draft.text,
                feeling=appraisal.value,
                thought=draft.thought,
                mood=snapshot.mood.explain(),
                coping=snapshot.coping.value,
                severity=round(snapshot.severity, 3),
                parts=len(draft.parts),
                chars=len(draft.text),
            )
        )
        await service.observe(
            context,
            channel_user_id=USER,
            appraisal=appraisal,
            now=moment,
            snapshot=snapshot,
            text=text,
        )

    return turns


async def _amain(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="心智状态真实模型探针")
    parser.add_argument("--out", type=Path, default=ROOT / "reports" / "probe-mind.json")
    parser.add_argument("--cold", action="store_true", help="跑「生人 vs 熟人」对照")
    parser.add_argument("--hostile", action="store_true", help="区分亲昵调侃与真实恶意的连续探针")
    args = parser.parse_args(argv)

    settings = get_settings()
    if not settings.deepseek_api_key:
        print("缺少 NEXUS_DEEPSEEK_API_KEY", file=sys.stderr)
        return 2

    generator = ReplyGenerator(
        DeepSeekProvider(settings.deepseek_api_key, default_model=settings.llm_model),
        _Clock(),
        ReplyGenerationConfig(model=settings.llm_model),
    )

    friend = Context(
        mind=MemoryMind(
            relationship=Relationship(
                familiarity=0.75,
                warmth=0.4,
                interaction_count=30,
                last_interaction_at=NOW - timedelta(hours=30),
            )
        )
    )

    report: dict[str, Any] = {"generated_at": NOW.isoformat(), "runs": {}}

    if args.cold:
        for label, context in (("stranger", Context()), ("friend", friend)):
            runs = await _run_sequence(generator, messages=(COLD_OPENER,), context=context)
            report["runs"][label] = [turn.__dict__ for turn in runs]
    else:
        runs = await _run_sequence(
            generator, messages=HOSTILE_PROVOKE if args.hostile else PROVOKE, context=friend
        )
        report["runs"]["provoke"] = [turn.__dict__ for turn in runs]
        feelings = [turn.feeling for turn in runs]
        copings = [turn.coping for turn in runs]
        report["feelings"] = feelings
        report["copings"] = copings
        # 第二阶段的核心验收：**情绪要变，但表达不能变成冷场**。
        # 所以"变冷"和"变暖"已经不是重点——重点是 coping 有没有沿
        # 阴阳→装委屈→短怼 这条社交化谱系移动，而不是一路沉默。
        report["has_reaction"] = any(item in {"annoyed", "hurt"} for item in feelings)
        report["never_stonewalled_before_hostility"] = "stonewall" not in copings
        report["has_warming"] = bool(feelings) and feelings[-1] in {
            "pleased",
            "warmed",
            "neutral",
        }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    for label, runs in report["runs"].items():
        print(f"\n===== {label} =====")
        for turn in runs:
            print(
                f"--- 轮 {turn['index']}  feeling={turn['feeling']} "
                f"coping={turn['coping']} severity={turn['severity']} mood={turn['mood']}"
            )
            print(f"对方：{turn['user']}")
            print(f"独白：{turn['thought']}")
            print(f"回复：{turn['reply']}")
    if not args.cold:
        print(
            f"\n有反应：{report['has_reaction']}  "
            f"未误入冷落：{report['never_stonewalled_before_hostility']}  "
            f"有回温：{report['has_warming']}"
        )
    print(f"\n报告：{args.out}")
    return 0


class _Clock:
    def now(self) -> datetime:
        return NOW


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")
    return asyncio.run(_amain(argv))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
