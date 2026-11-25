"""表情发送的验收指标（只读数据库 + 日志，不花钱、不碰微信）。

为什么要一个独立脚本：这些指标**全都能从现在就有的事实里算出来**，
而"我觉得她发得挺多样了"不是证据。V2.0 的目标写在这里，改完跑一遍就知道
是变好了还是只是换了张图刷屏。

指标（见《图片标签识别与发送V2.0升级》§14）：

* ``top1_share``：最高频那张占全部表情发送的比例（目标 < 25%，改造前 46%）
* ``sticker_rate``：配了表情的回复占比（目标 15~25%）
* ``same_sticker_24h``：同一张在 24 小时内出现最多的次数（目标 ≤ 4）
* ``would_favorite`` / ``favorited``：影子决策数与真收数
* ``drops`` / ``chosen``：日志里 `reply.sticker_dropped` 与 `reply.sticker_chosen` 的条数
  （前者为 0 且后者在涨，才说明"提示词与代码口径一致"这件事修好了）

``substitute_match``（选中的图与它写的 intent 是否一致）需要调用 embedding 服务，
所以**不在默认路径里**：那会让"跑一次验收"变成一次花钱的批处理。

用法::

    uv run python scripts/eval_stickers.py --days 7
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_STICKER_SQL = """
SELECT o.created_at, o.aggregate_id, p->>'media_ref'
FROM outbox o, LATERAL jsonb_array_elements(o.payload->'content_parts') p
WHERE o.event_type = 'response.ready'
  AND p->>'media_ref' LIKE 'sticker:%'
  AND o.created_at >= :since
ORDER BY o.created_at
"""

_REPLY_SQL = """
SELECT count(*) FROM outbox
WHERE event_type = 'response.ready' AND created_at >= :since
"""

_DROP_SQL = """
SELECT count(*) FROM outbox
WHERE event_type = 'response.ready' AND created_at >= :since
"""


def _run_psql(sql: str, since: datetime) -> list[list[str]]:
    """走 ``docker exec psql``：与项目其它排查脚本一致，不引入新依赖。"""
    command = [
        "docker",
        "exec",
        "nexus-postgres",
        "psql",
        "-U",
        "nexus",
        "-d",
        "nexus",
        "--csv",
        "-t",
        "-c",
        sql.replace(":since", f"'{since.isoformat()}'"),
    ]
    completed = subprocess.run(command, capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        print(completed.stderr.strip(), file=sys.stderr)
        return []
    return [line.split(",") for line in completed.stdout.strip().splitlines() if line]


def _count_log(pattern: str, days: int) -> int:
    log = ROOT / "logs" / "platform.log"
    if not log.is_file():
        return 0
    cutoff = datetime.now(UTC) - timedelta(days=days)
    total = 0
    matcher = re.compile(pattern)
    with log.open("r", encoding="utf-8", errors="ignore") as handle:
        for line in handle:
            if not matcher.search(line):
                continue
            stamp = re.search(r"(20\d\d-\d\d-\d\d[ T][\d:.]+)", line)
            if stamp is None:
                total += 1
                continue
            raw = stamp.group(1).replace(" ", "T").replace(".", "+", 1)
            try:
                moment = datetime.fromisoformat(raw).replace(tzinfo=UTC)
            except ValueError:
                total += 1
                continue
            if moment >= cutoff:
                total += 1
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description="表情发送验收指标（只读）")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()
    since = datetime.now(UTC) - timedelta(days=args.days)

    rows = _run_psql(_STICKER_SQL, since)
    total_replies = int((_run_psql(_REPLY_SQL, since) or [["0"]])[0][0] or 0)
    sends = [(row[0], row[1], row[2].removeprefix("sticker:")) for row in rows if len(row) == 3]
    counts = Counter(md5 for _, _, md5 in sends)
    per_conversation = Counter((conversation, md5) for _, conversation, md5 in sends)

    # 同一张在任意 24 小时窗口里最多出现几次。
    worst_24h = 0
    for md5 in counts:
        moments = sorted(_parse(row[0]) for row in sends if row[2] == md5)
        for index, moment in enumerate(moments):
            window = [item for item in moments[index:] if item - moment <= timedelta(hours=24)]
            worst_24h = max(worst_24h, len(window))

    top = counts.most_common(1)
    top_md5, top_count = top[0] if top else ("", 0)
    report = {
        "window_days": args.days,
        "replies": total_replies,
        "sticker_sends": len(sends),
        "sticker_rate": round(len(sends) / total_replies, 3) if total_replies else 0.0,
        "distinct_stickers": len(counts),
        "top1_share": round(top_count / len(sends), 3) if sends else 0.0,
        "top1_md5": top_md5[:8],
        "same_sticker_24h_max": worst_24h,
        "sends_per_conversation": len(per_conversation),
        "log_sticker_chosen": _count_log(r"reply\.sticker_chosen", args.days),
        "log_sticker_dropped": _count_log(r"reply\.sticker_dropped", args.days),
        "log_retrieval_empty": _count_log(r"reply\.sticker_retrieval_empty", args.days),
        "log_retrieval_failed": _count_log(r"reply\.sticker_retrieval_failed", args.days),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))

    problems: list[str] = []
    if report["sticker_sends"] and report["top1_share"] >= 0.25:
        problems.append(f"top1_share {report['top1_share']:.0%} ≥ 25%（同一张仍然过载）")
    if report["same_sticker_24h_max"] > 4:
        problems.append(
            f"同一张 24h 出现 {report['same_sticker_24h_max']} 次 > 4（全局闸没生效？）"
        )
    if report["log_retrieval_failed"]:
        problems.append("检索报错：向量服务/索引有问题，已退回清单")
    if report["log_retrieval_empty"] and not report["log_sticker_chosen"]:
        problems.append("检索恒为空且没有候选：检查启动日志里的 sticker_shelf_synced")
    for item in problems:
        print(f"[WARN] {item}")
    return 0 if not problems else 1


def _parse(value: str) -> datetime:
    """把 psql 的 CSV 时间戳（``2026-11-25 21:28:05.252909+08``）变成 UTC。

    **不能用 ``str.replace('.', '+')`` 那种小聪明**：小数点和时区偏移都以 ``+``
    分隔，替换一次就把整串弄坏，``fromisoformat`` 失败后全部退化成"现在"，
    于是"同一张 24 小时最多几次"会算出 72（所有发送挤进同一个窗口）——
    一个只在读数层面出错、看起来像真问题的假警报。
    """
    text = value.strip()
    match = re.match(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})", text)
    if match is None:
        return datetime.now(UTC)
    moment = datetime.fromisoformat(f"{match.group(1)}T{match.group(2)}")
    zone = re.search(r"([+-]\d{2})(?::?(\d{2}))?$", text)
    offset = timedelta(0)
    if zone is not None:
        # psql 给的是"本地时间+偏移"：减掉偏移才是 UTC。
        offset = timedelta(hours=int(zone.group(1)))
        if zone.group(2):
            offset += timedelta(minutes=int(zone.group(2)))
    return (moment - offset).replace(tzinfo=UTC)


if __name__ == "__main__":
    raise SystemExit(main())
