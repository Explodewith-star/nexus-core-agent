"""把开发库清回一个定义好的空状态。

为什么需要它：集成测试与真实运行**共用同一个库**（`settings.database_url`），
用例只在**开头** TRUNCATE，跑完会留下 residue —— `conversations` /
`outbox` / `chat_actions` 里全是测试构造的行。这些行不是无害的：

* `outbox` 里未投递的 ``response.ready`` 会被 relay 发布到 Redis，
  通道消费后**真的会去发**（dry 后端只打印，`uia` 后端会打开会话打字）；
* `chat_actions` / `/internal/stats` 的成本与判定分布被测试数据污染。

所以跑完 ``gate.py --full`` 之后、在起服务做真机验证之前，必须清一次。

用法::

    uv run python scripts/db_clean.py
"""

from __future__ import annotations

import asyncio
import sys

from redis.asyncio import Redis
from sqlalchemy import text

from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine
from nexus.shared.infra.outbox import DEFAULT_STREAM

#: 业务表。顺序无关（用 CASCADE），列全是为了让"清过了"这件事可核对。
_TABLES = (
    "inbound_events",
    "chat_actions",
    "outbox",
    "embeddings",
    "memory_candidates",
    "fact_records",
    "forget_requests",
    "messages",
    "conversations",
    "identity_aliases",
    "persons",
    "channel_identities",
    "autonomy_budgets",
    "audit_log",
    # 心智状态四张表。**必须在这里**：它们跨会话、按人存，不清的话
    # "重置开发环境"之后她仍然记得上次测试时被冒犯过，症状是
    # "刚建的库她还带着昨天的坏心情"。
    "agent_moods",
    # 她长出来的口味。不清的话"重置环境"之后她仍然带着上一轮的爱好。
    "agent_preferences",
    "relationship_states",
    "agent_thoughts",
    "agent_reflections",
    "nudge_log",
)


async def clean() -> None:
    settings = get_settings()
    engine = create_engine(settings.database_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"TRUNCATE {', '.join(_TABLES)} RESTART IDENTITY CASCADE"))
    finally:
        await engine.dispose()

    client = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        await client.delete(DEFAULT_STREAM)
    finally:
        await client.aclose()


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")
    asyncio.run(clean())
    print("开发库已清空（业务表 + 事件流）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
