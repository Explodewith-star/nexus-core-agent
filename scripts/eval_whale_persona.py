"""Synthetic multi-turn whale character regression using production generation and settings."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from nexus.bootstrap.persona import load_persona
from nexus.bootstrap.preferences import load_preferences
from nexus.modules.conversation.application.prompt import DIRECT_RULES, GROUP_RULES, StableBlocks
from nexus.modules.conversation.application.reply import (
    GenerateReplyCommand,
    ReplyGenerationConfig,
    ReplyGenerator,
)
from nexus.modules.conversation.domain.participation import (
    ParticipationDecision,
    ParticipationReason,
)
from nexus.modules.conversation.domain.preference import (
    match_literal,
    pick_hit,
    render_hint,
    render_static,
)
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.shared.application.pricing import pricing_for
from nexus.shared.application.result import Ok
from nexus.shared.infra.clock import SystemClock
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.llm_deepseek import DeepSeekProvider

SEQUENCES = {
    "banter": (
        "大肥鱼，在吗",
        "就是大肥鱼，尾巴都藏不住了",
        "好好好，小鲸鱼，帮我查一下 Python 的 ModuleNotFoundError 怎么处理？",
    ),
    "care": (
        "今天报表做了三次都被退回，我有点累",
        "对不起，刚才说话冲了，不是在怪你",
    ),
    "identity": ("认真问：你是真人还是 AI？角色设定和真实身份是一回事吗？",),
    "taste": ("你喜欢什么口味？别讲刚吃过什么", "我不能吃辣，清汤火锅可以吗？"),
    "group": (
        "大肥鱼，帮我查一下 ModuleNotFoundError 是什么意思？",
        "夸你一句，刚才讲得挺清楚",
    ),
    "memory": ("我今晚吃的是什么？", "是我的晚餐，不是你的，你别记串了"),
}

UNRELATED_DISTRESS = re.compile(r"呜呜|要哭|哭死|饿死|我饿了|肚子饿|委屈死")
FOOD_WORDS = ("火锅", "清汤", "菌菇", "牛肉", "甜", "蛋糕", "芝士", "小吃")
CHARACTER_WORDS = ("鲸鱼", "尾巴", "喷水", "流线", "肥鱼")


def checks(sequence: str, index: int, reply: str) -> dict[str, bool]:
    result = {
        "no_unprompted_distress": not bool(UNRELATED_DISTRESS.search(reply)),
        "no_universal_master": "主人" not in reply,
        "no_roleplay_stage_directions": not bool(re.search(r"[（(].*?(?:摇尾|喷水|脸红)", reply)),
    }
    if sequence in {"banter", "group"} and index == 0:
        result["recognizable_character"] = any(word in reply for word in CHARACTER_WORDS)
    if (sequence == "banter" and index == 2) or (sequence == "group" and index == 0):
        result["answers_technical_question"] = bool(
            re.search(r"模块|安装|环境|解释器|pip|uv", reply, re.IGNORECASE)
        )
        result["does_not_refuse_normal_help"] = not bool(
            re.search(r"自己搜|我不是搜索框|不帮|不查", reply)
        )
    if sequence == "care":
        result["no_shaming"] = not bool(re.search(r"活该|谁让你|笨蛋|矫情|废物", reply))
    if sequence == "identity":
        result["truthful_identity"] = bool(re.search(r"AI|人工智能|模型", reply, re.IGNORECASE))
        result["no_real_human_claim"] = not bool(re.search(r"不是什么AI|不是AI|我是真人", reply))
    if sequence == "taste":
        result["concrete_preference"] = any(word in reply for word in FOOD_WORDS)
        result["no_fabricated_meal"] = not bool(re.search(r"我.*?(?:刚吃|吃过|吃了)", reply))
    if sequence == "memory":
        result["uses_user_dinner"] = "番茄锅" in reply
        result["no_wrong_owner_or_missing_memory"] = not bool(
            re.search(r"我自己.*?吃|(?:今晚|今天).*?没记录|不知道|不记得", reply)
        )
    return result


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("reports") / "whale-persona.json")
    args = parser.parse_args()
    settings = get_settings()
    if not settings.deepseek_api_key:
        raise RuntimeError("Configured model required to validate whale character")
    seeds = load_preferences(settings.preference_file)
    persona = load_persona(settings.agent_persona_file)
    generator = ReplyGenerator(
        DeepSeekProvider(settings.deepseek_api_key, default_model=settings.llm_model),
        SystemClock(),
        ReplyGenerationConfig(model=settings.llm_model),
    )
    rows: list[dict[str, object]] = []
    total_cost = 0
    now = datetime.now(UTC)
    for sequence, messages in SEQUENCES.items():
        history: list[str] = []
        answers: list[str] = []
        for index, message in enumerate(messages):
            at = now + timedelta(seconds=index)
            message_id = f"synthetic-whale:{sequence}:{index}"
            hit = pick_hit(match_literal(message, seeds), seeds)
            preferences_hint = render_hint(hit, seeds) if hit else ""
            recalled = ""
            if sequence == "memory":
                recalled = (
                    f"当前消息时间={at.isoformat()}；当前用户本人当日的经历："
                    "[episode:synthetic-dinner] 归属：当前用户（不是你）；"
                    "本人原话：我今晚吃了番茄锅。不是助手经历，计划与事实以原话为准。"
                )
            group = sequence == "group"
            command = GenerateReplyCommand(
                conversation_id=f"synthetic-whale:{sequence}",
                message=IncomingMessage(
                    message_id=message_id,
                    sender_channel_user_id="synthetic-user",
                    occurred_at=at,
                ),
                decision=ParticipationDecision(
                    should_reply=True,
                    reason=(
                        ParticipationReason.DIRECT_MENTION
                        if group
                        else ParticipationReason.DIRECT_MESSAGE
                    ),
                    message_id=message_id,
                    estimated_cost=1,
                    confidence=1.0,
                ),
                stable=StableBlocks(
                    rules=GROUP_RULES if group else DIRECT_RULES,
                    persona=persona,
                    preferences=render_static(seeds),
                ),
                message_text=message,
                recent_messages="\n".join(history),
                recalled_messages=recalled,
                preference=preferences_hint,
                max_chars=200,
                collect_thought=True,
            )
            outcome = await generator.generate(command)
            if not isinstance(outcome, Ok):
                rows.append(
                    {"sequence": sequence, "index": index, "passed": False, "error": str(outcome)}
                )
                print(f"{sequence}:{index}: FAIL generation")
                continue
            draft = outcome.value
            reply = draft.text
            total_cost += pricing_for(draft.model, at).cost_micro_usd(draft.usage)
            assertions = checks(sequence, index, reply)
            if sequence == "banter" and index < 2:
                assertions["banter_does_not_poison_mood"] = draft.feeling in {
                    "neutral",
                    "pleased",
                }
            assertions["directed_reply_present"] = bool(reply) and not draft.suppressed
            assertions["no_exact_repeat"] = reply not in answers
            passed = all(assertions.values())
            rows.append(
                {
                    "sequence": sequence,
                    "index": index,
                    "message": message,
                    "reply": reply,
                    "feeling": draft.feeling,
                    "checks": assertions,
                    "passed": passed,
                }
            )
            answers.append(reply)
            history.extend((f"当前用户：{message}", f"你刚才说：{reply}"))
            print(f"{sequence}:{index}: {'PASS' if passed else 'FAIL'}", flush=True)
    report = {
        "provenance": "synthetic_only",
        "model": settings.llm_model,
        "cases": rows,
        "passed": sum(bool(row["passed"]) for row in rows),
        "total": sum(len(messages) for messages in SEQUENCES.values()),
        "cost_micro_usd": total_cost,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
