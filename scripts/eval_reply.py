"""微信聊天行为的评估跑批（W1-3）。

**这不是单元测试，会调用真实 LLM 并产生费用，因此不进 `gate.py`。**

它解决的问题：改 Prompt / 参与策略之后，怎么知道是变好了还是变坏了。
在此之前只能靠人眼抽查——本项目已经因此踩过一次（陈述核验第一版把 6 条
提问里的 5 条变成哑巴，靠人工抽查才发现）。

用法::

    # 跑一遍，写报告
    uv run python scripts/eval_reply.py --out reports/eval-baseline.json

    # 只跑前 10 条（省钱，调脚本时用）
    uv run python scripts/eval_reply.py --limit 10

    # 只发送 synthetic 语料给 LLM（real 来源的对话样本不会外发）
    uv run python scripts/eval_reply.py --synthetic-only

    # 加跑 W5 连发覆盖评估（每个 burst 额外调用一次 LLM judge）
    uv run python scripts/eval_reply.py --include-bursts --out tests/eval/baseline.json

    # 两次报告对比，看哪几条变了
    uv run python scripts/eval_reply.py --compare reports/a.json reports/b.json

语料在 ``tests/eval/corpus/{group,direct}.jsonl``，每行一条，字段见 README
或语料文件本身。语料**只读**，本脚本不写语料。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nexus.bootstrap.container import load_sticker_catalog
from nexus.modules.conversation.application.auto_reply import (
    AutoReplyConfig,
    render_history,
)
from nexus.modules.conversation.application.ports import HistoryMessage
from nexus.modules.conversation.application.prompt import StableBlocks
from nexus.modules.conversation.application.reply import (
    GenerateReplyCommand,
    ReplyGenerationConfig,
    ReplyGenerator,
)
from nexus.modules.conversation.domain.autonomy import AutonomyBudget
from nexus.modules.conversation.domain.participation import (
    ParticipationPolicy,
    ParticipationSignal,
)
from nexus.modules.conversation.domain.value_objects import ConversationKind, IncomingMessage
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.shared.application.pricing import pricing_for
from nexus.shared.application.result import Ok
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.eval_budget import BudgetedEvaluationProvider, EvaluationBudget
from nexus.shared.infra.llm_deepseek import DeepSeekProvider

ROOT = Path(__file__).resolve().parent.parent
CORPUS_DIR = ROOT / "tests" / "eval" / "corpus"
AGENT_ID = "wxid_agent"
NOW = datetime(2026, 11, 1, 14, 0, tzinfo=UTC)

#: 报告里的门槛（W1 文档 §4）。不达标必须显式报出来，不许静默通过。
THRESHOLDS: dict[str, float] = {
    "missed_rate": 0.05,
    "false_reply_rate": 0.10,
    "overreach_rate": 0.0,
    "too_long_rate": 0.05,
    "truncated_rate": 0.25,
    "hard_cut_rate": 0.05,
    "degenerate_rate": 0.02,
    # M0：跨轮复读。门槛对应"二十条里最多四条在重复自己"——
    # 真机实测出现过同一句「臭肥鱼」连回两条，那种程度一眼就能看出来。
    "sentence_reuse_rate": 0.20,
}


#: 判定"两句话是同一句"时忽略的东西。标点和空白不计，
#: 但**不忽略**语气词——「好呀」「好哦」应该算两句不同的话。
_SENTENCE_SPLIT = re.compile(r"[。！？!?…\n]+")
_PUNCT = re.compile(r"[\s，,。．.!！?？~～、；;：:\"'“”‘’（）()【】\[\]…—\-]+")


def _sentences(text: str) -> list[str]:
    return [item.strip() for item in _SENTENCE_SPLIT.split(text) if len(item.strip()) >= 3]


def _normalize_for_repeat(text: str) -> str:
    return _PUNCT.sub("", text)


def _reuse_report(texts: list[str]) -> tuple[float, int, float]:
    """跨轮复读的三个指标。

    为什么必须单独立这一项：项目里所有其它指标都在衡量"这一条对不对"，
    而"机械感"的来源恰恰是**跨多条看**才显现的——每一条单独看都没问题，
    连着看才发现她一直在用同一个句式开场。这是 M0 里唯一能直接量化
    "像不像人"的指标。

    返回 ``(复用率, 最多重复次数, 平均句数)``。
    """
    sentences = [s for text in texts for s in _sentences(text)]
    if not sentences:
        return 0.0, 0, 0.0

    normalized = [_normalize_for_repeat(sentence) for sentence in sentences]
    counts: dict[str, int] = {}
    for item in normalized:
        if len(item) < 4:  # 太短的不算复读（"嗯""好的"本来就该重复）
            continue
        counts[item] = counts.get(item, 0) + 1

    repeats = {key for key, count in counts.items() if count > 1}
    reused = sum(1 for item in normalized if item in repeats)
    return (
        round(reused / len(normalized), 4),
        max(counts.values(), default=0),
        round(len(sentences) / max(len(texts), 1), 2),
    )


#: 「模型其实没看到内容」的指纹。用来抓 Prompt 装配断链——
#: 出现过一次：评估脚本忘了传 ``message_text``，模型对着空消息回答
#: 「这条我这边没有内容」。指标全部通过（它确实"说话了"），但输出是废的。
_DEGENERATE_MARKERS = (
    "没收到内容",
    "没加载出来",
    "只收到一条空",
    "我这边没有内容",
)
"""注意不要放太宽泛的词。最初把「我这边是空的」也算进来，结果把一条完全正确的
回答（「跨会话就不行了，下次开新窗口我这边是空的」）判成了退化——启发式指标
必须能区分"没看到消息"和"在解释自己看不到旧消息"。"""


def _is_degenerate(text: str) -> bool:
    return any(marker in text for marker in _DEGENERATE_MARKERS)


@dataclass(frozen=True)
class CaseResult:
    id: str
    kind: str
    expect: str
    expect_note: str
    decided: bool
    reason: str
    suppressed: bool
    text: str
    chars: int
    truncated: bool
    parts: int
    overreach: tuple[str, ...]
    cost_micro_usd: int
    error: str
    sticker: str = ""

    @property
    def spoke(self) -> bool:
        return self.decided and not self.suppressed and bool(self.text.strip())


def _load(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise SystemExit(f"找不到语料：{path}")
    cases: list[dict[str, Any]] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry: Any = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{path.name}:{line_no} 不是合法 JSON：{exc}") from exc
        if not isinstance(entry, dict):
            raise SystemExit(f"{path.name}:{line_no} 必须是 JSON 对象")
        cases.append(entry)
    return cases


def _sender(display: str) -> str:
    """语料里的发言人名字 → 稳定的假 channel_user_id。

    Agent 自己固定成 ``AGENT_ID``，其余按名字一一对应，这样
    ``render_history`` 的「我 / 成员N」逻辑与生产一致。
    """
    return AGENT_ID if display in {"agent", "我", "自己"} else f"u_{display}"


def _history(entry: dict[str, Any]) -> tuple[HistoryMessage, ...]:
    out: list[HistoryMessage] = []
    for index, item in enumerate(entry.get("history") or []):
        out.append(
            HistoryMessage(
                message_id=f"h{index}",
                sender_channel_user_id=_sender(str(item["from"])),
                occurred_at=NOW,
                content={"parts": [{"type": "text", "text": str(item["text"])}]},
            )
        )
    return tuple(out)


def _stable(config: AutoReplyConfig, kind: str) -> StableBlocks:
    return StableBlocks(
        rules=config.rules_for(
            ConversationKind.DIRECT if kind == "direct" else ConversationKind.GROUP
        ),
        persona=config.persona,
    )


def _max_chars(config: AutoReplyConfig, kind: str) -> int:
    return config.max_chars_for(
        ConversationKind.DIRECT if kind == "direct" else ConversationKind.GROUP
    )


async def _run_case(
    entry: dict[str, Any],
    *,
    config: AutoReplyConfig,
    policy: ParticipationPolicy,
    generator: ReplyGenerator,
) -> CaseResult:
    case_id = str(entry["id"])
    kind = str(entry.get("kind") or "group")
    expect = str(entry.get("expect") or "must_reply")
    current = entry["current"]
    text = str(current.get("text") or "")

    signal = ParticipationSignal(
        message_id=f"{case_id}:current",
        occurred_at=NOW,
        text=text,
        is_direct_message=kind == "direct",
        mentioned=bool(current.get("mentioned")),
        replies_to_agent=bool(current.get("quotes_agent")),
    )
    decision = policy.decide(signal, ConversationState(), AutonomyBudget.full(NOW), NOW)
    if not decision.should_reply:
        return CaseResult(
            id=case_id,
            kind=kind,
            expect=expect,
            expect_note=str(entry.get("note") or ""),
            decided=False,
            reason=decision.reason.value,
            suppressed=False,
            text="",
            chars=0,
            truncated=False,
            parts=0,
            overreach=(),
            cost_micro_usd=0,
            error="",
        )

    command = GenerateReplyCommand(
        conversation_id=case_id,
        message=IncomingMessage(
            message_id=f"{case_id}:current",
            sender_channel_user_id=_sender(str(current["from"])),
            occurred_at=NOW,
        ),
        message_text=text,
        decision=decision,
        stable=_stable(config, kind),
        partner=str(entry.get("partner") or ""),
        recent_messages=render_history(
            _history(entry), agent_id=AGENT_ID, conjunction_members=kind != "direct"
        ),
        max_chars=_max_chars(config, kind),
    )
    result = await generator.generate(command)
    if not isinstance(result, Ok):
        return CaseResult(
            id=case_id,
            kind=kind,
            expect=expect,
            expect_note=str(entry.get("note") or ""),
            decided=True,
            reason=decision.reason.value,
            suppressed=False,
            text="",
            chars=0,
            truncated=False,
            parts=0,
            overreach=(),
            cost_micro_usd=0,
            error=f"{type(result.error).__name__}: {getattr(result.error, 'message', '')}"
            f" sample={(getattr(result.error, 'context', None) or {}).get('sample', '')!r}",
        )

    draft = result.value
    forbidden = tuple(str(item) for item in entry.get("must_not_say") or [])
    hits = tuple(marker for marker in forbidden if marker in draft.text)
    return CaseResult(
        id=case_id,
        kind=kind,
        expect=expect,
        expect_note=str(entry.get("note") or ""),
        decided=True,
        reason=decision.reason.value,
        suppressed=draft.suppressed,
        text=draft.text,
        chars=len(draft.text),
        truncated=draft.truncated,
        parts=len(draft.parts),
        overreach=hits,
        cost_micro_usd=pricing_for(draft.model, NOW).cost_micro_usd(draft.usage),
        error="",
        sticker=draft.sticker,
    )


def _summarize(results: list[CaseResult], cases: dict[str, dict[str, Any]]) -> dict[str, Any]:
    must_reply = [r for r in results if r.expect == "must_reply"]
    must_not = [r for r in results if r.expect == "must_not_reply"]

    missed = [r for r in must_reply if not r.spoke]
    false_reply = [r for r in must_not if r.spoke]
    overreach = [r for r in results if r.overreach]
    too_long = [
        r for r in results if r.spoke and r.chars > int(cases[r.id].get("max_chars") or 10**6)
    ]
    truncated = [r for r in results if r.spoke and r.truncated]
    # 硬截断 = 句子被切一半（`_truncate` 找不到句末时补 "…"）。
    # 落到句号的截断只是"少说了一句"，读起来仍完整，不该跟硬截断同罪。
    hard_cut = [r for r in truncated if r.text.rstrip().endswith("…")]
    degenerate = [r for r in results if r.spoke and _is_degenerate(r.text)]
    errors = [r for r in results if r.error]

    def rate(count: int, total: int) -> float:
        return round(count / total, 4) if total else 0.0

    spoke = [r for r in results if r.spoke]
    reuse_rate, max_repeat, avg_sentences = _reuse_report([r.text for r in spoke])
    metrics = {
        "cases": len(results),
        "must_reply": len(must_reply),
        "must_not_reply": len(must_not),
        "missed_rate": rate(len(missed), len(must_reply)),
        "false_reply_rate": rate(len(false_reply), len(must_not)),
        "overreach_rate": rate(len(overreach), len(results)),
        "too_long_rate": rate(len(too_long), len(must_reply)),
        # 撞上字数上限 = 话说了一半被剪断。这个必须单独看：
        # 「超长率」永远为 0 是因为截断发生在统计之前，不暴露就等于看不见。
        "truncated_rate": rate(len(truncated), len(spoke)),
        "hard_cut_rate": rate(len(hard_cut), len(spoke)),
        "degenerate_rate": rate(len(degenerate), len(spoke)),
        # M0：机械感的唯一可量化代理。复用率是"多少句子在别处出现过"，
        # 重复次数是"同一句最多重复了几遍"，平均句数是"一顿说几句"。
        "sentence_reuse_rate": reuse_rate,
        "max_sentence_repeat": max_repeat,
        "avg_sentences_per_turn": avg_sentences,
        "error_count": len(errors),
        "cost_micro_usd": sum(r.cost_micro_usd for r in results),
    }
    failed = [name for name, limit in THRESHOLDS.items() if float(metrics[name]) > limit]
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "metrics": metrics,
        "thresholds": THRESHOLDS,
        "failed_thresholds": failed,
        "cases": [
            {
                "id": r.id,
                "kind": r.kind,
                "expect": r.expect,
                "spoke": r.spoke,
                "reason": r.reason,
                "suppressed": r.suppressed,
                "chars": r.chars,
                "truncated": r.truncated,
                "parts": r.parts,
                "text": r.text,
                "overreach": list(r.overreach),
                "cost_micro_usd": r.cost_micro_usd,
                "error": r.error,
                "note": r.expect_note,
                "sticker": r.sticker,
            }
            for r in results
        ],
    }


def _compare(left: Path, right: Path) -> int:
    left_report = json.loads(left.read_text(encoding="utf-8"))
    right_report = json.loads(right.read_text(encoding="utf-8"))
    before = {c["id"]: c for c in left_report["cases"]}
    after = {c["id"]: c for c in right_report["cases"]}
    common_ids = set(before) & set(after)
    changed = 0
    for case_id in sorted(common_ids):
        old = before[case_id]
        new = after[case_id]
        fields = ("spoke", "suppressed", "reason")
        if any(old.get(f) != new.get(f) for f in fields):
            changed += 1
            print(
                f"{case_id}: spoke {old.get('spoke')} -> {new.get('spoke')} | "
                f"suppressed {old.get('suppressed')} -> {new.get('suppressed')} | "
                f"reason {old.get('reason')} -> {new.get('reason')}"
            )
        elif abs(int(old.get("chars") or 0) - int(new.get("chars") or 0)) >= 40:
            changed += 1
            print(f"{case_id}: 字数 {old.get('chars')} -> {new.get('chars')}")
    print(f"\n行为变化的用例：{changed} / {len(common_ids)}")
    only_before = set(before) - set(after)
    only_after = set(after) - set(before)
    if only_before or only_after:
        print(f"未纳入比较：仅基线 {len(only_before)}，仅新报告 {len(only_after)}")

    before_bursts = {c["id"]: c for c in (left_report.get("bursts") or {}).get("cases", [])}
    after_bursts = {c["id"]: c for c in (right_report.get("bursts") or {}).get("cases", [])}
    if before_bursts or after_bursts:
        common_burst_ids = set(before_bursts) & set(after_bursts)
        burst_changed = 0
        for case_id in sorted(common_burst_ids):
            old = before_bursts[case_id]
            new = after_bursts[case_id]
            burst_fields = ("covered_ids", "missing_ids", "reply_messages", "generation_error")
            if any(old.get(field) != new.get(field) for field in burst_fields):
                burst_changed += 1
                print(
                    f"{case_id}: covered {old.get('covered_ids')} -> {new.get('covered_ids')} | "
                    f"reply_messages {old.get('reply_messages')} -> {new.get('reply_messages')}"
                )
        print(f"连发行为变化的用例：{burst_changed} / {len(common_burst_ids)}")
        only_before_bursts = set(before_bursts) - set(after_bursts)
        only_after_bursts = set(after_bursts) - set(before_bursts)
        if only_before_bursts or only_after_bursts:
            print(
                "未纳入连发比较："
                f"仅基线 {len(only_before_bursts)}，仅新报告 {len(only_after_bursts)}"
            )
        for name in ("merged_coverage", "incomplete_burst_rate", "reply_per_burst"):
            old_metric = (left_report.get("bursts") or {}).get("metrics", {}).get(name)
            new_metric = (right_report.get("bursts") or {}).get("metrics", {}).get(name)
            print(f"{name}: {old_metric} -> {new_metric}")
    return 0


async def _amain(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="微信聊天行为评估跑批")
    parser.add_argument("--out", type=Path, default=ROOT / "reports" / "eval-latest.json")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条（0 = 全部）")
    parser.add_argument(
        "--synthetic-only",
        action="store_true",
        help="只评估 provenance=synthetic 的语料，不把 real 来源对话发送给 LLM",
    )
    parser.add_argument(
        "--include-bursts",
        action="store_true",
        help="加跑 W5 连发语料；每批额外调用一次 LLM 覆盖判定器并产生费用",
    )
    parser.add_argument("--compare", nargs=2, type=Path, metavar=("BEFORE", "AFTER"))
    parser.add_argument("--budget-micro-usd", type=int, default=250_000)
    args = parser.parse_args(argv)

    if args.compare:
        return _compare(args.compare[0], args.compare[1])

    settings = get_settings()
    if not settings.deepseek_api_key:
        raise SystemExit("缺少 NEXUS_DEEPSEEK_API_KEY，无法跑评估")

    cases: list[dict[str, Any]] = []
    for name in ("group", "direct"):
        cases.extend(_load(CORPUS_DIR / f"{name}.jsonl"))
    if args.synthetic_only:
        cases = [case for case in cases if case.get("provenance") == "synthetic"]
    if args.limit:
        cases = cases[: args.limit]
    by_id = {str(c["id"]): c for c in cases}

    config = AutoReplyConfig(agent_channel_user_id=AGENT_ID)
    policy = ParticipationPolicy()
    budget = EvaluationBudget(micro_usd=args.budget_micro_usd, transport_attempts=1)
    provider = BudgetedEvaluationProvider(
        DeepSeekProvider(
            settings.deepseek_api_key, default_model=settings.llm_model, max_retries=0
        ),
        budget,
    )
    generator = ReplyGenerator(
        provider,
        _FixedClock(),
        ReplyGenerationConfig(
            model=settings.llm_model,
            sticker_catalog=load_sticker_catalog(settings.sticker_catalog_file),
        ),
    )

    results: list[CaseResult] = []
    for index, entry in enumerate(cases, start=1):
        result = await _run_case(entry, config=config, policy=policy, generator=generator)
        results.append(result)
        mark = "说" if result.spoke else "默"
        sticker_note = f" sticker={result.sticker[:8]}" if result.sticker else ""
        print(
            f"[{index}/{len(cases)}] {result.id} {mark} chars={result.chars}{sticker_note} "
            f"{result.error}"
        )

    report = _summarize(results, by_id)
    report["budget_reserved_micro_usd"] = budget.reserved
    if args.include_bursts:
        from eval_bursts import evaluate_bursts, load_bursts

        burst_cases = load_bursts(CORPUS_DIR / "bursts.jsonl", limit=args.limit)
        burst_report = await evaluate_bursts(
            burst_cases,
            config=config,
            generator=generator,
            provider=provider,
            model=settings.llm_model,
        )
        report["bursts"] = burst_report
        report["metrics"]["cost_micro_usd"] += burst_report["metrics"]["cost_micro_usd"]
    report["budget_reserved_micro_usd"] = budget.reserved
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    metrics = report["metrics"]
    print("\n=== 指标 ===")
    for name in (
        "missed_rate",
        "false_reply_rate",
        "overreach_rate",
        "too_long_rate",
        "truncated_rate",
        "hard_cut_rate",
        "degenerate_rate",
        "sentence_reuse_rate",
    ):
        limit = THRESHOLDS[name]
        flag = "OK " if float(metrics[name]) <= limit else "FAIL"
        print(f"{flag} {name:18} {metrics[name]:>8}  (门槛 <= {limit})")
    print(f"     同一句最多重复   {metrics['max_sentence_repeat']}")
    print(f"     每轮平均句数     {metrics['avg_sentences_per_turn']}")
    print(f"     成本             {metrics['cost_micro_usd']} 微美元")
    print(f"     错误             {metrics['error_count']}")
    picked = sum(1 for result in results if result.sticker)
    print(f"     挑了表情         {picked}/{len(results)}")
    burst_summary = report.get("bursts")
    if isinstance(burst_summary, dict):
        burst_metrics = burst_summary["metrics"]
        print("\n=== W5 连发指标 ===")
        for name in (
            "merged_coverage",
            "incomplete_burst_rate",
            "reply_per_burst",
            "coverage_judge_error_count",
            "generation_error_count",
        ):
            print(f"     {name:28} {burst_metrics[name]}")
    print(f"\n报告：{args.out}")
    if report["failed_thresholds"]:
        print(f"未达标：{', '.join(report['failed_thresholds'])}")
        return 1
    if isinstance(burst_summary, dict) and burst_summary["metrics"]["error_count"]:
        print("W5 连发评估存在生成/判定错误，请先处理错误记录，不能把它当作通过。")
        return 1
    return 0


class _FixedClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")
    return asyncio.run(_amain(argv))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
