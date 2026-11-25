"""看"这一轮会给出哪几张表情"——检索链路的单点探针。

为什么要它：检索出问题时，症状**从不报错**，只是"她挑的图总是差一点"。
没有这个入口，人会一路怀疑 prompt、怀疑标签、怀疑模型，而真正的原因可能只是
向量库空着、或者 SQL 参数类型判不出来（2026-11-25 上线当晚就是后者：
`reply.sticker_retrieval_failed error_type=ProgrammingError`，每轮静默退回清单）。

用法::

    # 用一句"她会想说什么"来查候选
    uv run python scripts/probe_sticker_retrieval.py --query "你骂我也没用"

    # 连她的状态一起给（真实路径就是这么拼的）
    uv run python scripts/probe_sticker_retrieval.py --query "别骂了" --state "有点烦"

    # 只看库里有多少张、有没有向量，不调用 embedding
    uv run python scripts/probe_sticker_retrieval.py --inventory
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from nexus.modules.conversation.domain.sticker_shelf import StickerState  # noqa: E402
from nexus.modules.conversation.infrastructure.stickers import (  # noqa: E402
    SqlStickerShelf,
)
from nexus.shared.infra.clock import SystemClock  # noqa: E402
from nexus.shared.infra.config import get_settings  # noqa: E402
from nexus.shared.infra.embedding_siliconflow import (  # noqa: E402
    SiliconFlowEmbeddingProvider,
)


async def _inventory(session_factory: async_sessionmaker) -> dict[str, object]:
    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT s.state, count(*), count(s.labels->'substitutes') "
                    "FROM agent_stickers s GROUP BY 1"
                )
            )
        ).all()
        vectors = await session.scalar(
            text("SELECT count(*) FROM embeddings WHERE object_type='sticker'")
        )
        unreached = await session.scalar(
            text(
                "SELECT count(*) FROM agent_stickers s WHERE s.state = :state AND NOT EXISTS ("
                "SELECT 1 FROM embeddings e WHERE e.object_type='sticker' "
                "AND e.object_id = s.md5)"
            ),
            {"state": StickerState.FAVORITED.value},
        )
    return {
        "by_state": [list(row) for row in rows],
        "sticker_vectors": int(vectors or 0),
        "favorited_without_vector": int(unreached or 0),
    }


async def main() -> int:
    parser = argparse.ArgumentParser(description="表情检索探针")
    parser.add_argument("--query", default="", help="检索用的那句话")
    parser.add_argument("--state", default="", help="她此刻的状态（会拼进查询）")
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--inventory", action="store_true", help="只看库存与向量，不调用 embedding")
    args = parser.parse_args()

    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        print(json.dumps(await _inventory(session_factory), ensure_ascii=False, indent=2))
        if args.inventory:
            return 0
        if not args.query:
            print("需要 --query（或只用 --inventory）", file=sys.stderr)
            return 2
        if not settings.siliconflow_api_key:
            print("没有 NEXUS_SILICONFLOW_API_KEY，无法检索", file=sys.stderr)
            return 2
        provider = SiliconFlowEmbeddingProvider(
            settings.siliconflow_api_key,
            model=settings.embedding_model,
            base_url=settings.siliconflow_base_url,
            dimension=settings.embedding_dimension,
        )
        shelf = SqlStickerShelf(session_factory, embedding=provider)
        query = f"{args.query}\n{args.state}".strip()
        hits = await shelf.search(
            tenant_id=settings.channel_tenant_id,
            channel_instance_id=settings.channel_instance_id,
            query=query,
            limit=args.limit,
            now=SystemClock().now(),
        )
        if not hits:
            print("候选为空：向量库没索引、或全部在冷却/停用", file=sys.stderr)
            return 1
        for index, hit in enumerate(hits, 1):
            label = hit.labels
            print(
                f"{index}. {hit.md5[:8]}  sim={hit.similarity:.3f}  "
                f"能替代：{'／'.join(label.substitutes)}  | 场景：{label.scene}"
            )
        return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
