"""把"这个功能上线之前教她的东西"补进 `agent_knowledge`（一次性回填）。

背景：`agent_knowledge` 是 2026-11-17 才加的。之前教的语录只存在于 `messages`
（对话历史）里，而她**读不到自己的历史**当作长期记忆——所以重启之后"你教我的那段
还记得吗"必然答不出来，而模型会拿别处听过的句子顶上（13:35 的「世人皆求光」
就是这么编出来的）。

判定完全复用领域层：`detect_teaching` / `classify_sensitivity` / `decide_lock`，
所以回填出来的行和实时教学**走同一套规则**，不会出现"回填的能跨群、新教的不能"。

    uv run python scripts/backfill_knowledge.py            # 只看会写什么（默认）
    uv run python scripts/backfill_knowledge.py --apply    # 真的写

默认只打印。`--apply` 按时间正序走在线授知的来源校验和版本写入。
无法核验原消息的引用由在线授知处理。

幂等：同一个 `source_message_id` 已存在就跳过，重复跑不会把版本号推到几百。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from nexus.modules.conversation.domain.knowledge import (  # noqa: E402
    Consent,
    KnowledgeEntry,
    body_before_instruction,
    classify_sensitivity,
    decide_lock,
    detect_teaching,
    require_body,
    topic_of,
)
from nexus.modules.conversation.infrastructure.knowledge import (  # noqa: E402
    SqlAgentKnowledgeRepository,
    SqlPendingTeachingStore,
)
from nexus.modules.conversation.infrastructure.repositories import (  # noqa: E402
    SqlMemoryLearningPolicyStore,
)
from nexus.modules.knowledge.api import contains_forbidden_text  # noqa: E402
from nexus.shared.infra.config import get_settings  # noqa: E402

_QUOTE_PLACEHOLDERS = (
    "[引用了一个",
    "[非文本]",
    "[图片]",
    "[语音]",
    "[表情]",
    "[视频]",
    "[文件]",
    "[链接]",
)


def _texts(content: object) -> tuple[str, str]:
    """(本条自己的话, 被引用的那段话)。"""
    if not isinstance(content, dict):
        return "", ""
    body: list[str] = []
    quoted: list[str] = []
    for part in content.get("parts") or ():
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            body.append(part["text"])
        elif part.get("type") == "quote":
            candidate = part.get("quoted_text")
            if (
                isinstance(candidate, str)
                and candidate.strip()
                and not candidate.strip().startswith(_QUOTE_PLACEHOLDERS)
            ):
                quoted.append(candidate.strip())
    return "\n".join(body).strip(), "\n".join(quoted)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真的写库（默认只打印）")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument(
        "--repair",
        action="store_true",
        help="只修已入库的脏数据：把 body 里自带的指令尾行剥掉（不新增行、不改版本号）",
    )
    parser.add_argument(
        "--pair",
        action="store_true",
        help="按「正文 + 指令分几条发」的方式回填（窗口内同一发送者的连续消息一起看）",
    )
    args = parser.parse_args()

    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    agent_id = settings.agent_channel_user_id or ""
    pending_store = SqlPendingTeachingStore(
        factory,
        agent_id=agent_id,
        verify_sources=True,
        source_learning_gate=SqlMemoryLearningPolicyStore.source_allows_learning,
    )

    if args.repair:
        await _repair(factory, apply=args.apply)
        await engine.dispose()
        return

    if args.pair:
        await _pair(factory, settings=settings, apply=args.apply, days=args.days)
        await engine.dispose()
        return

    written = skipped = 0
    try:
        async with factory() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            """
                        SELECT m.message_id, c.tenant_id, c.channel_instance_id, m.conversation_id,
                               m.sender_channel_user_id, m.occurred_at, m.content
                        FROM messages m
                        JOIN conversations c ON c.conversation_id = m.conversation_id
                        WHERE m.sender_channel_user_id <> :agent
                          AND c.tenant_id = :tenant AND c.channel_instance_id = :instance
                          AND NOT m.memory_learning_blocked
                          AND m.occurred_at > now() - make_interval(days => :days)
                        ORDER BY m.occurred_at ASC
                        """
                        ),
                        {
                            "agent": agent_id,
                            "days": args.days,
                            "tenant": settings.channel_tenant_id,
                            "instance": settings.channel_instance_id,
                        },
                    )
                )
                .mappings()
                .all()
            )
            existing = {
                row[0]
                for row in (
                    await session.execute(text("SELECT source_message_id FROM agent_knowledge"))
                ).all()
            }

        for row in rows:
            body_text, _ = _texts(row["content"])
            intent = detect_teaching(body_text)
            if intent is None or intent.pending:
                continue
            try:
                body = require_body(intent.body)
            except Exception as exc:  # ????/????????????
                print(f"  skip ({type(exc).__name__}) {row['message_id']}")
                continue
            if row["message_id"] in existing:
                skipped += 1
                print(
                    f"  skip (已回填) {row['occurred_at']:%m-%d %H:%M} "
                    f"{intent.kind.value:<10} {body[:40]}"
                )
                continue
            sensitivity, source = classify_sensitivity(
                body, intent.kind, forbidden=contains_forbidden_text(body)
            )
            lock_state, consent = decide_lock(sensitivity, Consent.PENDING)
            entry = KnowledgeEntry(
                tenant_id=row["tenant_id"],
                channel_instance_id=row["channel_instance_id"],
                agent_id=agent_id,
                knowledge_id=str(uuid.uuid4()),
                topic=intent.topic,
                kind=intent.kind,
                body=body,
                sensitivity=sensitivity,
                sensitivity_source=source,
                lock_state=lock_state,
                consent=consent,
                taught_by=row["sender_channel_user_id"],
                source_message_id=row["message_id"],
                instruction_message_id=row["message_id"],
                source_conversation_id=row["conversation_id"],
                version=1,
                valid_from=_aware(row["occurred_at"]),
            )
            print(
                f"  {'write' if args.apply else 'would write'} "
                f"{entry.valid_from:%m-%d %H:%M} {entry.kind.value:<10} "
                f"sens={entry.sensitivity.value:<8} lock={entry.lock_state.value:<8} "
                f"len={len(body):<5} {body[:50]!r}"
            )
            if args.apply:
                saved = await pending_store.capture(entry, pending_message_id=None)
                written += int(saved is not None)
    finally:
        await engine.dispose()

    verb = "写入" if args.apply else "待写入"
    print(f"\n{verb} {written if args.apply else 0} 条，跳过 {skipped} 条（已回填）")
    if not args.apply:
        print("确认无误后加 --apply 真写。")


def _aware(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    raise TypeError(json.dumps(str(value)))


async def _pair(factory: async_sessionmaker, *, settings: object, apply: bool, days: int) -> None:
    """按「正文 + 指令分几条发」回填。

    真机上用户是这样教的（2026-11-17 22:00）：
    ```
    13:56:27  <四行诗>          ← 正文，没有指令词
    13:56:33  这段记好了         ← 指令，没有正文
    13:56:39  是仙尊励志的语录    ← 补充
    ```
    单条判定一条都认不出来，所以这里按"窗口内同一发送者的连续消息"成组，
    交给和线上完全相同的 `KnowledgeService.learn_batch`。
    """
    from nexus.modules.conversation.application.knowledge import (
        KnowledgeConfig,
        KnowledgeService,
    )
    from nexus.modules.knowledge.api import contains_forbidden_text

    agent_id = settings.agent_channel_user_id or ""
    tenant_id = settings.channel_tenant_id
    instance_id = settings.channel_instance_id
    service = KnowledgeService(
        SqlAgentKnowledgeRepository(factory),
        agent_id=agent_id,
        forbidden=contains_forbidden_text,
        config=KnowledgeConfig(enabled=True),
        pending_store=SqlPendingTeachingStore(
            factory,
            agent_id=agent_id,
            verify_sources=True,
            source_learning_gate=SqlMemoryLearningPolicyStore.source_allows_learning,
        ),
    )
    _probe = KnowledgeService(
        _ShadowRepo(),
        agent_id=agent_id,
        forbidden=contains_forbidden_text,
        config=KnowledgeConfig(enabled=True),
    )
    async with factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        """
                    SELECT m.message_id, m.conversation_id, m.sender_channel_user_id,
                           m.occurred_at, m.content
                    FROM messages m
                    JOIN conversations c ON c.conversation_id = m.conversation_id
                    WHERE m.sender_channel_user_id <> :agent
                      AND c.tenant_id = :tenant AND c.channel_instance_id = :instance
                      AND NOT m.memory_learning_blocked
                      AND m.occurred_at > now() - make_interval(days => :days)
                    ORDER BY m.conversation_id, m.occurred_at
                    """
                    ),
                    {"agent": agent_id, "days": days, "tenant": tenant_id, "instance": instance_id},
                )
            )
            .mappings()
            .all()
        )
        existing = {
            row[0]
            for row in (
                await session.execute(text("SELECT source_message_id FROM agent_knowledge"))
            ).all()
        }
        existing_bodies = {
            row[0].strip()
            for row in (
                await session.execute(
                    text("SELECT body FROM agent_knowledge WHERE valid_to IS NULL")
                )
            ).all()
        }

    groups: list[list[dict]] = []
    current: list[dict] = []
    for row in rows:
        if current and (
            row["conversation_id"] != current[-1]["conversation_id"]
            or row["sender_channel_user_id"] != current[-1]["sender_channel_user_id"]
            or (row["occurred_at"] - current[-1]["occurred_at"]).total_seconds() > 180
        ):
            groups.append(current)
            current = []
        current.append(dict(row))
    if current:
        groups.append(current)

    written = 0
    for group in groups:
        window = group[:5]
        if any(item["message_id"] in existing for item in window):
            continue
        messages = tuple(
            (
                item["message_id"],
                _texts(item["content"])[0],
                _texts(item["content"])[1],
            )
            for item in window
        )
        if not any(text_value.strip() for _, text_value, _ in messages):
            continue
        # 先让影子仓储判一遍：**判据与写库完全同源**，只是不落盘。
        # 这样 dry-run 和 --apply 的结论必然一致，也才能在写之前拦掉重复。
        entry = await _probe.learn_batch(
            tenant_id=tenant_id,
            channel_instance_id=instance_id,
            conversation_id=window[0]["conversation_id"],
            sender_channel_user_id=window[0]["sender_channel_user_id"],
            messages=messages,
            now=_aware(window[0]["occurred_at"]),
        )
        if entry is None:
            continue
        if entry.body.strip() in existing_bodies:
            print(f"  skip (已在库) {window[0]['occurred_at']:%m-%d %H:%M} {entry.body[:40]!r}")
            continue
        if not apply:
            print(
                f"  would write {window[0]['occurred_at']:%m-%d %H:%M} "
                f"{entry.kind.value:<10} len={len(entry.body):<5} {entry.body[:45]!r}"
            )
            continue
        saved = await service.learn_batch(
            tenant_id=tenant_id,
            channel_instance_id=instance_id,
            conversation_id=window[0]["conversation_id"],
            sender_channel_user_id=window[0]["sender_channel_user_id"],
            messages=messages,
            now=_aware(window[0]["occurred_at"]),
        )
        if saved is None:
            continue
        existing_bodies.add(saved.body.strip())
        written += 1
        print(
            f"  write {window[0]['occurred_at']:%m-%d %H:%M} "
            f"{entry.kind.value:<10} len={len(entry.body):<5} {entry.body[:45]!r}"
        )

    print(f"\n{'写入' if apply else '待写入'} {written if apply else 0} 条（按批配对）")
    if not apply:
        print("确认无误后加 --apply 真写。")


class _ShadowRepo:
    """dry-run 用的只读替身：接住写入但不落库。"""

    def __init__(self) -> None:
        self.rows: list = []

    async def supersede_and_add(self, entry: object) -> None:
        self.rows.append(entry)

    async def active(self, **_kwargs: object) -> tuple:
        return tuple(self.rows)

    async def matching(self, **_kwargs: object) -> tuple:
        return ()

    async def set_lock(self, **_kwargs: object) -> None:
        return None

    async def forget_by_source(self, **_kwargs: object) -> int:
        return 0


async def _repair(factory: async_sessionmaker, *, apply: bool) -> None:
    """把 `body` 里自带的指令尾行剥掉。

    真机上出现过一次：对方引用自己那条「四行诗 + 记住这段…语录」再问"背会了吗"，
    引用内容整段进了 `body`。不修的话她会把「记住这段十分正能量的仙尊语录」
    当成诗的一部分背出来。
    """
    async with factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT knowledge_id, body, topic, valid_to FROM agent_knowledge "
                        "WHERE kind = 'quote' ORDER BY recorded_at"
                    )
                )
            )
            .mappings()
            .all()
        )
    changed = 0
    for row in rows:
        cleaned = body_before_instruction(row["body"])
        if not cleaned or cleaned == row["body"]:
            continue
        changed += 1
        head = cleaned.replace("\n", " ")[:40]
        print(
            f"  {'fix' if apply else 'would fix'} act={'y' if row['valid_to'] is None else 'n'} "
            f"len {len(row['body'])} -> {len(cleaned)} {head!r}"
        )
        if apply:
            async with factory() as session, session.begin():
                await session.execute(
                    text(
                        "UPDATE agent_knowledge "
                        "SET body = :body, topic = :topic "
                        "WHERE knowledge_id = :knowledge_id"
                    ),
                    {
                        "body": cleaned,
                        "topic": topic_of(cleaned, "quote"),
                        "knowledge_id": row["knowledge_id"],
                    },
                )
    verb = "修复" if apply else "待修复"
    print(f"\n{verb} {changed if apply else 0} 条")


asyncio.run(main())
