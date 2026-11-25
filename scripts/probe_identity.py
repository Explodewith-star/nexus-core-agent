"""认人链路探针（只读，不碰微信、不调模型）。

为什么需要它：认人这块前后修过五次，每次都能"看起来对"，而真实症状
（问「少萝是谁」答不知道）只有真机才能发现。根因之一是**没有任何东西
能一次看到整条链路**——名字检测、别名、画像、熟人册、工具调用分散在五处。

两个模式：

```powershell
# 1) 诊断：这条问题现在能查到什么（纯读库，不花钱）
uv run python scripts/probe_identity.py --chat 57171225270@chatroom --ask "少萝是谁"
uv run python scripts/probe_identity.py --chat wxid_zmc0nknlz49h22 --ask "羊驼是谁"

# 2) 审计：最近出站响应里到底调没调工具（判"改了有没有生效"）
uv run python scripts/probe_identity.py --audit --hours 24
```

``--chat`` 接受 ``xxx@chatroom`` / 私聊 wxid；给会话名也行（按 conversations.title 找）。

**它不证明模型会答对**，只证明"该有的数据都在、且名字能对上"。模型那一层
由 ``--audit`` 的 ``tool_calls`` 与真机回复共同判断。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text

from nexus.modules.conversation.infrastructure.encounters import (
    SqlPersonEncounterRepository,
    SqlPersonSummaryRepository,
)
from nexus.modules.conversation.infrastructure.social import SqlNamedPeopleQuery
from nexus.modules.identity.api import build_lookup_display_names
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.db import create_engine, create_session_factory


def _engine() -> Any:
    return create_engine(get_settings().database_url)


async def _resolve_conversation(session: Any, chat: str) -> str:
    if chat.endswith("@chatroom") or chat.startswith("wxid_"):
        return chat
    row = (
        await session.execute(
            text(
                "SELECT conversation_id FROM conversations "
                "WHERE title = :t OR display_name = :t LIMIT 1"
            ),
            {"t": chat},
        )
    ).first()
    if row is None:
        raise SystemExit(f"找不到会话「{chat}」，可以直接传 conversation_id")
    return str(row[0])


async def diagnose(chat: str, question: str) -> int:
    engine = _engine()
    factory = create_session_factory(engine)
    try:
        async with factory() as session:
            conversation_id = await _resolve_conversation(session, chat)
            kind = (
                await session.execute(
                    text("SELECT kind FROM conversations WHERE conversation_id = :c"),
                    {"c": conversation_id},
                )
            ).scalar_one_or_none()
            print(f"会话 {conversation_id}（{kind or '未知类型'}）")
            print(f"问题：{question}")

            named = await SqlNamedPeopleQuery(factory).people_named_in(
                conversation_id=conversation_id,
                text=question,
                # 与 worker 同一口径：私聊跨会话查，群聊只在会话内（R1 红线）。
                any_conversation=kind == "direct",
            )
            print(f"\n[1] 名字检测命中 {len(named)} 人")
            for name, user_id in named:
                print(f"    - {name} → {user_id}")

            for name, user_id in named:
                rows = (
                    await session.execute(
                        text(
                            "SELECT alias FROM person_aliases "
                            "WHERE channel_user_id = :u AND valid_to IS NULL ORDER BY valid_from"
                        ),
                        {"u": user_id},
                    )
                ).all()
                display = (
                    await session.execute(
                        text(
                            "SELECT display_name FROM channel_identities "
                            "WHERE channel_user_id = :u LIMIT 1"
                        ),
                        {"u": user_id},
                    )
                ).scalar_one_or_none()
                encounters = (
                    await session.execute(
                        text(
                            "SELECT conversation_id, first_seen_at, message_count, intro_kind "
                            "FROM person_encounters WHERE subject_channel_user_id = :u "
                            "ORDER BY first_seen_at"
                        ),
                        {"u": user_id},
                    )
                ).all()
                facts = (
                    await session.execute(
                        text(
                            "SELECT predicate, value FROM fact_records "
                            "WHERE subject_identity_id IN ("
                            "  SELECT identity_id FROM channel_identities "
                            "  WHERE channel_user_id = :u"
                            ") AND status = 'active' LIMIT 10"
                        ),
                        {"u": user_id},
                    )
                ).all()
                print(f"\n[2] {name}（{user_id}）")
                print(f"    显示名：{display or '（无）'}")
                print(f"    别名：{', '.join(row[0] for row in rows) or '（无）'}")
                print(f"    相识：{len(encounters)} 个会话")
                for conversation, first_seen, count, intro in encounters[:3]:
                    print(f"      · {conversation} · {first_seen:%Y-%m-%d} · {count} 条 · {intro}")
                if facts:
                    print("    事实：" + "；".join(f"{p}={v}" for p, v in facts[:6]))
                else:
                    print("    事实：（无）")

            if not named:
                print(
                    "\n[!] 一个名字都没检测到——那这一轮模型只能靠上下文猜，"
                    "这正是'忽好忽坏'的来源。检查语句里用的称呼是否在 person_aliases 里。"
                )
            else:
                print("\n[3] 这一轮会注入「【X】就是你说的这个人：<画像>」")

            if kind == "direct":
                # **必须走生产同一份查询**（PersonDirectory/EncounterTracker 用的那个）。
                # 这里以前是一段手写 SQL，于是探针看到的是"20 条、同一人重复 3 次、
                # 按第一次见排序"，而模型看到的是另一套——探针成了第六个口径，
                # 专门用来让人误判（2026-11-25 就是照着它讨论"认人"的）。
                settings_row = (
                    await session.execute(
                        text(
                            "SELECT tenant_id, channel_instance_id FROM conversations "
                            "WHERE conversation_id = :c"
                        ),
                        {"c": conversation_id},
                    )
                ).first()
                tenant_id, instance_id = (
                    (settings_row[0], settings_row[1]) if settings_row else ("t1", "wx-1")
                )
                repo_cls: Any = (
                    SqlPersonSummaryRepository
                    if get_settings().person_summary_projection
                    else SqlPersonEncounterRepository
                )
                repo = repo_cls(factory, display_names=build_lookup_display_names(factory))
                roster = await repo.recent(
                    tenant_id=tenant_id,
                    channel_instance_id=instance_id,
                    since=datetime.now(UTC) - timedelta(days=30),
                    limit=15,
                    exclude_user_ids=(get_settings().agent_channel_user_id,),
                )
                print(f"\n[4] 私聊走「熟人册」，最近 {len(roster)} 人（模型看到的就是这些名字）")
                for person in roster:
                    aliases_row = (
                        await session.execute(
                            text(
                                "SELECT string_agg(alias, '、' ORDER BY valid_from) "
                                "  FROM person_aliases "
                                "WHERE tenant_id = :t AND channel_instance_id = :i "
                                "  AND channel_user_id = :u AND valid_to IS NULL"
                            ),
                            {
                                "t": tenant_id,
                                "i": instance_id,
                                "u": person.subject_channel_user_id,
                            },
                        )
                    ).scalar()
                    name = person.subject_display_name or person.subject_channel_user_id
                    print(
                        f"    · {name}"
                        f"（也叫 {aliases_row or '（无）'}）"
                        f" · 最近 {person.last_seen_at:%Y-%m-%d}"
                    )
            else:
                print("    （群聊不走熟人册，只靠上面的名字检测）")
    finally:
        await engine.dispose()
    return 0


async def audit(hours: int) -> int:
    engine = _engine()
    try:
        async with engine.connect() as conn:
            since = datetime.now(UTC) - timedelta(hours=hours)
            total = (
                await conn.execute(
                    text("SELECT count(*) FROM outbox WHERE created_at >= :s"), {"s": since}
                )
            ).scalar_one()
            rows = (
                await conn.execute(
                    text(
                        "SELECT created_at, payload->'audit'->'tool_calls' AS tc "
                        "FROM outbox WHERE created_at >= :s "
                        "AND payload->'audit' IS NOT NULL ORDER BY created_at DESC LIMIT 500"
                    ),
                    {"s": since},
                )
            ).all()
        used = [row for row in rows if row[1]]
        print(f"最近 {hours} 小时：出站 {total} 条，带审计的 {len(rows)} 条，")
        print(f"**调过工具的 {len(used)} 条**")
        for created_at, calls in used[:10]:
            names = [item.get("name") for item in calls if isinstance(item, dict)]
            print(f"  {created_at:%Y-%m-%d %H:%M} {names}")
        if not used:
            print(
                "  一条都没有 = 模型仍然没在用工具。先确认 /health 的 "
                "memory_tools 相关项与 NEXUS_MEMORY_TOOLS_ENABLED，"
                "再看 tools 与 json_mode 是否被同时下发。"
            )
    finally:
        await engine.dispose()
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="认人链路探针（只读）")
    parser.add_argument("--chat", help="conversation_id 或会话名")
    parser.add_argument("--ask", default="", help="要诊断的那句话，例如「少萝是谁」")
    parser.add_argument("--audit", action="store_true", help="统计最近出站响应的 tool_calls")
    parser.add_argument("--hours", type=int, default=24)
    args = parser.parse_args(argv)
    if args.audit:
        return asyncio.run(audit(args.hours))
    if not args.chat:
        parser.error("要么给 --chat（配 --ask），要么给 --audit")
    return asyncio.run(diagnose(args.chat, args.ask or "（未给问题，只看这个人的全部称呼）"))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
