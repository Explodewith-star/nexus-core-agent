"""兴趣分阈值校准（W4-3）。

**为什么需要这个脚本**：``group_interest_threshold`` 决定"什么时候主动开口"。
直接沿用 0.6 是拍脑袋——bge-m3 对中文短句的余弦普遍偏高，0.6 可能意味着
"几乎什么都算相关"，也可能是"几乎什么都不算"。两种错法在群里都很显眼：
前者乱插嘴，后者永远是哑巴。

所以先用真实 embedding 量一遍「相关」与「不相关」两类的分布，再按数据选阈值。

用法::

    uv run python scripts/calibrate_interest.py

输出每一类的分位点与建议阈值，以及**误判风险**（用该阈值时两类各有多少条越界）。
真实画像攒起来之后，把 ``RELATED`` / ``UNRELATED`` 换成真实消息再跑一次。
"""

from __future__ import annotations

import asyncio
import statistics
import sys

from nexus.modules.conversation.infrastructure.interest import EmbeddingInterestScorer
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.embedding_siliconflow import SiliconFlowEmbeddingProvider

#: 假设这个人的画像（W4 只取「他关心什么」这类谓词的值）。
PROFILE = ("在学摄影", "喜欢骑行", "露营", "在追芙莉莲")

#: 明显与他的兴趣相关 —— 应当拿到高分。
RELATED = (
    "周末想去看个摄影展",
    "新买了个镜头，拍出来全是虚的",
    "有没有人一起去环城骑行",
    "露营装备清单谁有",
    "芙莉莲第二季看了吗",
    "这周末天气好适合出去走走拍照",
    "我的相机电池老是撑不住一天",
    "推荐个入门级的微单",
    "骑车通勤一个月瘦了五斤",
    "帐篷选三季还是四季的",
)

#: 明显与该兴趣无关 —— 应当拿到低分。刻意选同一语域（技术/日常）的句子，
#: 否则"无关"太好区分，测出来的分布会过于乐观。
UNRELATED = (
    "redis 内存满了怎么排查",
    "这个报错 KeyError tenant_id 是什么意思",
    "今晚吃什么",
    "我下班了先撤",
    "同意，就按这个方案做",
    "服务器要续费了",
    "帮我看看这段 SQL 能不能加索引",
    "会议改到三点",
    "这个需求又改了",
    "docker 容器起不来",
)


async def _scores(scorer: EmbeddingInterestScorer, texts: tuple[str, ...]) -> list[float]:
    return [await scorer.score(text=text, terms=PROFILE) for text in texts]


def _report(name: str, values: list[float]) -> None:
    ordered = sorted(values)
    print(
        f"{name:10} n={len(ordered)} "
        f"min={ordered[0]:.3f} p25={ordered[len(ordered) // 4]:.3f} "
        f"median={statistics.median(ordered):.3f} "
        f"p75={ordered[len(ordered) * 3 // 4]:.3f} max={ordered[-1]:.3f}"
    )


async def _amain() -> int:
    settings = get_settings()
    if not settings.siliconflow_api_key:
        raise SystemExit("缺少 NEXUS_SILICONFLOW_API_KEY，无法校准")

    provider = SiliconFlowEmbeddingProvider(
        settings.siliconflow_api_key,
        model=settings.embedding_model,
        base_url=settings.siliconflow_base_url,
        dimension=settings.embedding_dimension,
    )
    scorer = EmbeddingInterestScorer(provider)

    related = await _scores(scorer, RELATED)
    unrelated = await _scores(scorer, UNRELATED)

    print("\n=== 分数分布 ===")
    _report("相关", related)
    _report("不相关", unrelated)

    # 建议阈值：让"误沉默"（相关被判无关）与"乱插嘴"（无关被判相关）都尽量少。
    # 主动开口的风险远高于沉默，所以并列时取更高的那个。
    best_threshold = 0.0
    best_score = -1.0
    threshold = 0.30
    while threshold <= 0.95:
        hits = sum(1 for value in related if value >= threshold)
        false_hits = sum(1 for value in unrelated if value >= threshold)
        # 惩罚偏向：一次误插嘴按两次误沉默计
        score = hits - 2 * false_hits
        if score > best_score:
            best_score = score
            best_threshold = threshold
        threshold = round(threshold + 0.01, 2)

    hits = sum(1 for value in related if value >= best_threshold)
    false_hits = sum(1 for value in unrelated if value >= best_threshold)
    print("\n=== 建议阈值 NEXUS_INTEREST_THRESHOLD ===")
    print(f"阈值 = {best_threshold:.2f}")
    print(f"相关命中 {hits}/{len(related)}（其余会沉默）")
    print(f"无关误插 {false_hits}/{len(unrelated)}（其余正确沉默）")
    if false_hits:
        print("⚠️ 仍有无关消息被判相关：这套阈值只适合灰度，不要直接放量")
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")
    return asyncio.run(_amain())


if __name__ == "__main__":
    raise SystemExit(main())
