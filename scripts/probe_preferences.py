"""偏好系统的真机探针：用真实 embedding / 真实模型验证 P1–P3 的验收条件。

**为什么必须跑真机**：阈值 0.58 是在真 embedding 上测出来的。单测只能证明
"分数高于阈值就会命中"，证明不了"火锅真的能过、摄影真的过不了"——
后者取决于具体模型把这两句话放在向量空间的哪个位置，任何本地替身都替代不了。

用法::

    uv run python scripts/probe_preferences.py            # 只打 embedding 分
    uv run python scripts/probe_preferences.py --live      # 追加真模型一致性检查

`--live` 会真的调用模型（花钱），不进闸门。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from nexus.bootstrap.preferences import load_preferences  # noqa: E402
from nexus.modules.conversation.domain.preference import (  # noqa: E402
    decide_interest,
    pick_hit,
    render_static,
)
from nexus.modules.conversation.infrastructure.preference import (  # noqa: E402
    EmbeddingPreferenceMatcher,
)
from nexus.shared.application.result import Ok  # noqa: E402
from nexus.shared.infra.config import get_settings  # noqa: E402
from nexus.shared.infra.embedding_siliconflow import (  # noqa: E402
    SiliconFlowEmbeddingProvider,
)

#: 回答里必须出现的具体线索（她的口味词）。
KEYWORDS = (
    "火锅",
    "牛油",
    "毛肚",
    "鸭肠",
    "甜",
    "蛋糕",
    "芝士",
    "奶茶",
    "烧烤",
    "小吃",
)

#: 应该命中的句子（她自己的口味）。
SHOULD_HIT = [
    "晚上去吃火锅吗，牛油锅",
    "新开了家甜品店，那个提拉米苏绝了",
    "今天点了份糖水，甜得刚刚好",
    "有没有人一起吃毛肚鸭肠",
    "我超想吃火锅的",
    # 2026-11-11 补 gaming / pets 两条偏好，语料同步——不补就等于没校准。
    "今晚开黑吗，我想上分",
    "那个单机游戏你通关了吗",
    "我家猫又把花盆打翻了",
    "楼下那只流浪狗生了一窝小狗",
]

#: 不该命中的句子（别人的兴趣、工作、生活琐事）。
SHOULD_MISS = [
    "这个 bug 我调了一下午",
    "周末去爬山，海拔两千米",
    "最近在学摄影，拍星空",
    "刚开完会，明天还要汇报",
    "你在干嘛呢",
    "这道题好难啊",
    # 新偏好最容易误伤的一类：她没参与的话题、纯工作、泛生活。
    "这周 KPI 又没达标",
    "房租又要涨了",
]


async def score_all() -> int:
    settings = get_settings()
    provider = SiliconFlowEmbeddingProvider(
        settings.siliconflow_api_key,
        model=settings.embedding_model,
        base_url=settings.siliconflow_base_url,
        dimension=settings.embedding_dimension,
    )
    seeds = load_preferences(settings.preference_file)
    matcher = EmbeddingPreferenceMatcher(provider)
    groups = {item.pref_id: item.topics for item in seeds}
    threshold = settings.interest_threshold

    failures = 0
    print(f"阈值 = {threshold}（种子 {len(seeds)} 条）\n")

    for label, corpus, expect_hit in (
        ("应当命中", SHOULD_HIT, True),
        ("不应命中", SHOULD_MISS, False),
    ):
        print(f"--- {label} ---")
        for text in corpus:
            scores = await matcher.score_groups(text=text, groups=groups)
            hit = pick_hit(scores, seeds)
            ok = decide_interest(hit, threshold=threshold, weight_threshold=0.30)
            best = max(scores.items(), key=lambda item: item[1]) if scores else ("-", 0.0)
            mark = "OK " if ok == expect_hit else "!! "
            if ok != expect_hit:
                failures += 1
            print(f"  {mark}{best[1]:.3f}  {best[0]:<14} {text}")

    print(f"\n结论：{'全部符合预期' if failures == 0 else f'{failures} 条不符合预期'}")
    return failures


async def run_live() -> int:
    """P1 验收：连问五次「你喜欢吃什么」，答案必须一致且具体。"""
    from datetime import UTC, datetime

    from nexus.bootstrap.persona import load_persona
    from nexus.bootstrap.preferences import load_preferences
    from nexus.modules.conversation.application.prompt import StableBlocks
    from nexus.modules.conversation.application.reply import (
        GenerateReplyCommand,
        ReplyGenerationConfig,
        ReplyGenerator,
    )
    from nexus.modules.conversation.domain.participation import (
        ParticipationDecision,
        ParticipationReason,
    )
    from nexus.modules.conversation.domain.value_objects import IncomingMessage
    from nexus.shared.infra.clock import SystemClock
    from nexus.shared.infra.llm_deepseek import DeepSeekProvider

    settings = get_settings()
    generator = ReplyGenerator(
        DeepSeekProvider(settings.deepseek_api_key, default_model=settings.llm_model),
        SystemClock(),
        ReplyGenerationConfig(model=settings.llm_model),
    )
    seeds = load_preferences(settings.preference_file)
    stable = StableBlocks(
        rules="你是群里的一个普通成员，用中文口语聊天，一两句话。",
        persona=load_persona(settings.agent_persona_file),
        preferences=render_static(seeds),
    )
    decision = ParticipationDecision(
        should_reply=True,
        reason=ParticipationReason.DIRECT_MESSAGE,
        message_id="probe:1",
        estimated_cost=1,
        confidence=1.0,
    )
    answers: list[str] = []
    for index in range(5):
        text = f"你喜欢吃什么呀（第{index + 1}次问）"
        command = GenerateReplyCommand(
            conversation_id="probe",
            message=IncomingMessage(
                message_id=f"probe:{index}",
                sender_channel_user_id="wxid_probe",
                occurred_at=datetime.now(UTC),
            ),
            decision=decision,
            stable=stable,
            message_text=text,
            max_chars=120,
        )
        result = await generator.generate(command)
        if not isinstance(result, Ok):
            print(f"  {index + 1}. <失败：{result.error}>")
            continue
        answers.append(result.value.text)

    # Windows 控制台读中文会乱码，写文件再读才是可靠做法。
    report = ROOT / "probe_preferences_live.txt"
    report.write_text(
        "\n\n".join(f"[{index}] {answer}" for index, answer in enumerate(answers, 1)),
        encoding="utf-8",
    )

    # 一致性不等于逐字相同：真人每次问也会换措辞。要验的是
    # **她有没有一个稳定的具体答案**——五次都要落到自己的口味上。
    concrete = [any(keyword in answer for keyword in KEYWORDS) for answer in answers]
    print(f"落到具体口味上的次数：{sum(concrete)}/{len(answers)}")
    print(f"明细见 {report.name}")
    return 0 if all(concrete) and answers else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="追加真模型一致性检查")
    args = parser.parse_args()

    failures = asyncio.run(score_all())
    if args.live:
        failures += asyncio.run(run_live())
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
