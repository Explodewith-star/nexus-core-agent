"""Evaluate WeChat sticker use from channel-confirmed send receipts."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict, deque
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TypedDict

from redis import Redis, RedisError

from nexus.shared.infra.config import get_settings

RECEIPT_RETENTION_DAYS = 35


class StickerReport(TypedDict):
    replies: int
    sticker_sends: int
    sticker_rate: float
    distinct_stickers: int
    top1_share: float
    top1_md5: str
    same_sticker_24h_max: int
    distinct_conversations: int


def summarize(
    rows: Sequence[tuple[str, float]], reply_ids: Sequence[str], *, window_hours: float = 24
) -> StickerReport:
    counts: Counter[str] = Counter()
    windows: dict[str, deque[float]] = defaultdict(deque)
    conversations: set[str] = set()
    sticker_replies: set[str] = set()
    worst = 0
    for member, sent_at in rows:
        part, conversation, md5 = json.loads(member)
        sticker_replies.add(part.rsplit("#", 1)[0])
        counts[md5] += 1
        conversations.add(conversation)
        window = windows[md5]
        while window and sent_at - window[0] >= window_hours * 3600:
            window.popleft()
        window.append(sent_at)
        worst = max(worst, len(window))
    replies = len(set(reply_ids) | sticker_replies)
    top = counts.most_common(1)
    top_md5, top_count = top[0] if top else ("", 0)
    return {
        "replies": replies,
        "sticker_sends": len(rows),
        "sticker_rate": round(len(sticker_replies) / replies, 3) if replies else 0.0,
        "distinct_stickers": len(counts),
        "top1_share": round(top_count / len(rows), 3) if rows else 0.0,
        "top1_md5": top_md5[:8],
        "same_sticker_24h_max": worst,
        "distinct_conversations": len(conversations),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="按微信通道回读确认评估表情发送")
    window = parser.add_mutually_exclusive_group()
    window.add_argument("--days", type=int)
    window.add_argument("--since", help="ISO 8601 timestamp with timezone")
    args = parser.parse_args()
    now = datetime.now(UTC)
    if args.since:
        try:
            since = datetime.fromisoformat(args.since)
        except ValueError:
            parser.error("--since 必须是 ISO 8601 时间")
        if since.tzinfo is None:
            parser.error("--since 必须带时区")
    else:
        since = now - timedelta(days=args.days if args.days is not None else 7)
    if since >= now or now - since > timedelta(days=RECEIPT_RETENTION_DAYS):
        parser.error(f"统计起点须在最近 {RECEIPT_RETENTION_DAYS} 天内")
    settings = get_settings()
    scope = f"{settings.channel_tenant_id}:{settings.channel_instance_id}"
    try:
        with Redis.from_url(settings.redis_url, decode_responses=True) as redis:
            pipeline = redis.pipeline()
            pipeline.zrangebyscore(
                f"nexus:sticker:confirmed:{scope}", since.timestamp(), "+inf", withscores=True
            )
            pipeline.zrangebyscore(f"nexus:reply:confirmed:{scope}", since.timestamp(), "+inf")
            rows, replies = pipeline.execute()
        report = summarize(rows, replies)
    except (RedisError, ValueError) as exc:
        print(f"[ERROR] 读取通道确认记录失败 ({type(exc).__name__})")
        return 2
    print(json.dumps({"since": since.isoformat(), **report}, ensure_ascii=False, indent=2))
    if not report["replies"]:
        print("[WARN] 观察窗口内没有确认回执，无法验收")
        return 2
    problems = []
    if not 0.15 <= report["sticker_rate"] <= 0.25:
        problems.append("表情回复占比超出目标范围 15%–25%")
    if report["top1_share"] >= 0.25:
        problems.append("最高频单图占比达到或超过 25%")
    limit = settings.sticker_same_global_per_day
    if limit and report["same_sticker_24h_max"] > limit:
        problems.append(f"同一张表情在 24 小时内超过 {limit} 次")
    for item in problems:
        print(f"[WARN] {item}")
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
