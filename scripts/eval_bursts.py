"""W5 stage-3 evaluation for multi-message turns.

Each burst gets one generated reply and one LLM coverage-judge call. This is
an evaluation tool, not a production dependency; it is deliberately excluded
from ``gate.py`` because it calls the paid LLM endpoint.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from nexus.bootstrap.persona import load_persona
from nexus.bootstrap.preferences import load_preferences
from nexus.modules.conversation.application.auto_reply import (
    AutoReplyConfig,
    PendingTurn,
    render_history,
    render_turn,
    speaker_labels,
    speakers_label,
)
from nexus.modules.conversation.application.ports import HistoryMessage, PendingMessage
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
from nexus.modules.conversation.domain.preference import render_static
from nexus.modules.conversation.domain.value_objects import ConversationKind, IncomingMessage
from nexus.shared.application.llm import LlmMessage, LlmProvider, LlmRequest, LlmRole
from nexus.shared.application.pricing import pricing_for
from nexus.shared.application.result import Ok
from nexus.shared.infra.clock import SystemClock
from nexus.shared.infra.config import get_settings
from nexus.shared.infra.eval_budget import BudgetedEvaluationProvider, EvaluationBudget
from nexus.shared.infra.llm_deepseek import DeepSeekProvider

ROOT = Path(__file__).resolve().parents[1]
CORPUS_PATH = ROOT / "tests" / "eval" / "corpus" / "bursts.jsonl"
AGENT_ID = "wxid_agent"
NOW = datetime(2026, 11, 1, 14, 0, tzinfo=UTC)
MAX_BURST_MESSAGES = 5
MAX_JUDGE_ATTEMPTS = 3


def load_bursts(path: Path, *, limit: int = 0) -> list[dict[str, Any]]:
    """Load and validate burst cases before making any paid model calls."""
    if not path.is_file():
        raise SystemExit(f"找不到连发语料：{path}")

    cases: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry: Any = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{path.name}:{line_no} 不是合法 JSON：{exc}") from exc
        if not isinstance(entry, dict):
            raise SystemExit(f"{path.name}:{line_no} 必须是 JSON 对象")

        case_id = str(entry.get("id") or "")
        messages = entry.get("messages")
        required = entry.get("must_cover")
        if not case_id or case_id in seen_ids:
            raise SystemExit(f"{path.name}:{line_no} id 缺失或重复：{case_id!r}")
        if not isinstance(messages, list) or not 2 <= len(messages) <= MAX_BURST_MESSAGES:
            raise SystemExit(f"{path.name}:{line_no} messages 必须是 2–{MAX_BURST_MESSAGES} 条")
        if not isinstance(required, list) or not required:
            raise SystemExit(f"{path.name}:{line_no} must_cover 必须至少包含一个子问题")
        required_ids: set[str] = set()
        for item in required:
            if (
                not isinstance(item, dict)
                or not str(item.get("id") or "").strip()
                or not str(item.get("text") or "").strip()
            ):
                raise SystemExit(f"{path.name}:{line_no} must_cover 项必须有 id 和 text")
            item_id = str(item["id"])
            if item_id in required_ids:
                raise SystemExit(f"{path.name}:{line_no} must_cover id 重复：{item_id}")
            required_ids.add(item_id)
        for item in messages:
            if (
                not isinstance(item, dict)
                or not str(item.get("from") or "").strip()
                or not str(item.get("text") or "").strip()
            ):
                raise SystemExit(f"{path.name}:{line_no} 每条消息都必须有 from 和 text")

        seen_ids.add(case_id)
        cases.append(entry)
        if limit and len(cases) >= limit:
            break
    return cases


@dataclass(frozen=True)
class CoverageDecision:
    item_id: str
    covered: bool
    evidence: str


def parse_coverage(
    raw: str, required_ids: Sequence[str], *, reply: str
) -> tuple[CoverageDecision, ...]:
    """Parse judge decisions; every positive must cite verbatim reply evidence.

    Unknown IDs, missing decisions, and ungrounded evidence are errors rather
    than silent success-shaped fallbacks.
    """
    candidate = raw.strip()
    if not candidate:
        raise ValueError("coverage judge returned empty content")
    if candidate.startswith("```"):
        candidate = candidate.removeprefix("```json").removeprefix("```").strip()
        if candidate.endswith("```"):
            candidate = candidate[:-3].strip()
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", candidate, flags=re.DOTALL)
        if match is None:
            raise
        payload = json.loads(match.group(0))
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ValueError("coverage judge JSON must contain an 'items' array")
    required = set(required_ids)
    decisions: dict[str, CoverageDecision] = {}
    for item in payload["items"]:
        if not isinstance(item, dict):
            raise ValueError("coverage judge items must be objects")
        item_id = item.get("id")
        covered = item.get("covered")
        evidence = item.get("evidence")
        if (
            not isinstance(item_id, str)
            or type(covered) is not bool
            or not isinstance(evidence, str)
        ):
            raise ValueError("coverage judge item requires string id/evidence and boolean covered")
        if item_id in decisions:
            raise ValueError(f"coverage judge returned duplicate ID: {item_id}")
        decisions[item_id] = CoverageDecision(
            item_id=item_id,
            covered=covered,
            evidence=evidence,
        )

    unknown = set(decisions) - required
    if unknown:
        raise ValueError(f"coverage judge returned unknown IDs: {sorted(unknown)}")
    omitted = required - set(decisions)
    if omitted:
        raise ValueError(f"coverage judge omitted IDs: {sorted(omitted)}")
    for decision in decisions.values():
        if decision.covered:
            if not decision.evidence or decision.evidence not in reply:
                raise ValueError(
                    f"coverage evidence for {decision.item_id} is not a verbatim reply substring"
                )
        elif decision.evidence:
            raise ValueError(f"uncovered item {decision.item_id} must have empty evidence")
    return tuple(decisions[item_id] for item_id in required_ids)


def burst_metrics(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Calculate aggregate coverage and physical replies per input burst.

    A burst with no generated reply contributes zero covered items and zero
    physical messages. If any judge failed, merged_coverage is ``None`` rather
    than a success-shaped or failure-shaped guess; the error count is reported
    alongside it.
    """
    total_bursts = len(cases)
    required_count = sum(len(case["required_ids"]) for case in cases)
    covered_count = sum(len(case["covered_ids"]) for case in cases)
    judge_errors = sum(bool(case.get("judge_error")) for case in cases)
    judge_retries = sum(int(case.get("judge_retries", 0)) for case in cases)
    generation_errors = sum(bool(case.get("generation_error")) for case in cases)
    actual_messages = sum(int(case["reply_messages"]) for case in cases)
    incomplete = sum(
        not case["spoke"] or bool(case["missing_ids"])
        for case in cases
        if not case.get("judge_error")
    )
    evaluable_bursts = sum(not case.get("judge_error") for case in cases)

    return {
        "bursts": total_bursts,
        "required_items": required_count,
        "covered_items": covered_count,
        "merged_coverage": (
            round(covered_count / required_count, 4)
            if required_count and not judge_errors
            else None
        ),
        "incomplete_burst_rate": (
            round(incomplete / evaluable_bursts, 4) if evaluable_bursts else None
        ),
        "reply_per_burst": round(actual_messages / total_bursts, 4) if total_bursts else 0.0,
        "physical_reply_messages": actual_messages,
        "generation_error_count": generation_errors,
        "coverage_judge_error_count": judge_errors,
        "coverage_judge_retry_count": judge_retries,
    }


def _speaker(display: str) -> str:
    return AGENT_ID if display in {"agent", "我", "自己"} else f"u_{display}"


def _history(entry: Mapping[str, Any]) -> tuple[HistoryMessage, ...]:
    return tuple(
        HistoryMessage(
            message_id=f"{entry['id']}:history:{index}",
            sender_channel_user_id=_speaker(str(item["from"])),
            occurred_at=NOW - timedelta(minutes=len(entry.get("history") or []) - index),
            content={"parts": [{"type": "text", "text": str(item["text"])}]},
        )
        for index, item in enumerate(entry.get("history") or [])
    )


def _pending_messages(
    entry: Mapping[str, Any], *, kind: ConversationKind
) -> tuple[PendingMessage, ...]:
    raw_messages = entry["messages"]
    count = len(raw_messages)
    return tuple(
        PendingMessage(
            message_id=f"{entry['id']}:{index}",
            conversation_id=str(entry["id"]),
            tenant_id="eval",
            workspace_id=None,
            channel_type="wechat_desktop",
            channel_instance_id="eval",
            conversation_kind=kind,
            sender_channel_user_id=_speaker(str(item["from"])),
            occurred_at=NOW - timedelta(seconds=count - index - 1),
            content={"parts": [{"type": "text", "text": str(item["text"])}]},
            channel_sequence=index,
        )
        for index, item in enumerate(raw_messages)
    )


def compare_reports(before_path: Path, after_path: Path) -> int:
    """Compare two saved synthetic-burst reports without calling the LLM."""
    before = json.loads(before_path.read_text(encoding="utf-8"))
    after = json.loads(after_path.read_text(encoding="utf-8"))
    old_cases = {case["id"]: case for case in before["cases"]}
    new_cases = {case["id"]: case for case in after["cases"]}
    changed = 0
    fields = ("covered_ids", "missing_ids", "reply_messages", "generation_error", "judge_error")
    for case_id in sorted(set(old_cases) | set(new_cases)):
        old = old_cases.get(case_id, {})
        new = new_cases.get(case_id, {})
        if any(old.get(field) != new.get(field) for field in fields):
            changed += 1
            print(
                f"{case_id}: covered {old.get('covered_ids')} -> {new.get('covered_ids')} | "
                f"missing {old.get('missing_ids')} -> {new.get('missing_ids')} | "
                f"physical replies {old.get('reply_messages')} -> {new.get('reply_messages')}"
            )
    print(f"burst cases changed: {changed}/{len(set(old_cases) | set(new_cases))}")
    old_metrics = before["metrics"]
    new_metrics = after["metrics"]
    for name in ("merged_coverage", "incomplete_burst_rate", "reply_per_burst", "error_count"):
        print(f"{name}: {old_metrics.get(name)} -> {new_metrics.get(name)}")
    return 0


async def _judge_coverage(
    provider: LlmProvider,
    *,
    model: str,
    messages: Sequence[Mapping[str, str]],
    required: Sequence[Mapping[str, str]],
    reply: str,
) -> tuple[tuple[CoverageDecision, ...], int, str, int]:
    required_ids = tuple(str(item["id"]) for item in required)
    request = LlmRequest(
        model=model,
        temperature=0.1,
        # DeepSeek Flash may spend completion tokens on internal reasoning.
        # Keep each evidence quote short, but leave enough room for the final JSON.
        max_output_tokens=2048,
        json_mode=False,
        messages=(
            LlmMessage(
                role=LlmRole.SYSTEM,
                content=(
                    "判断回复是否实质回应每个 required item。简短但具体的回答也算覆盖；"
                    "仅提关键词、答非所问或明确说不知道不算。covered=true 时，evidence"
                    "必须是回复中的原样短子串（最多 20 字）；否则 covered=false 且 evidence 为空。"
                    "对每个 required item 恰好输出一项。只输出 JSON："
                    '{"items":[{"id":"q1","covered":true,"evidence":"原文短引"}]}。'
                    "不解释，不增删 ID。"
                ),
            ),
            LlmMessage(
                role=LlmRole.USER,
                content=json.dumps(
                    {
                        "input_messages": list(messages),
                        "required_items": list(required),
                        "reply": reply,
                    },
                    ensure_ascii=False,
                ),
            ),
        ),
    )
    total_cost = 0
    last_error = ""
    for attempt in range(MAX_JUDGE_ATTEMPTS):
        response = await provider.complete(request)
        total_cost += pricing_for(response.model, NOW).cost_micro_usd(response.usage)
        try:
            return (
                parse_coverage(response.text, required_ids, reply=reply),
                total_cost,
                "",
                attempt,
            )
        except ValueError as exc:
            last_error = (
                f"{type(exc).__name__}: {exc}; finish_reason={response.finish_reason!r}; "
                f"output_tokens={response.usage.output_tokens}; "
                f"response_sample={response.text[:160]!r}"
            )
            if attempt < MAX_JUDGE_ATTEMPTS - 1:
                print(
                    f"coverage judge returned invalid JSON; "
                    f"retry {attempt + 1}/{MAX_JUDGE_ATTEMPTS - 1}"
                )
    return (), total_cost, last_error, MAX_JUDGE_ATTEMPTS - 1


async def evaluate_bursts(
    entries: Sequence[dict[str, Any]],
    *,
    config: AutoReplyConfig,
    generator: ReplyGenerator,
    provider: LlmProvider,
    model: str,
) -> dict[str, Any]:
    """Generate one response per burst, then judge sub-question coverage."""
    cases: list[dict[str, Any]] = []
    for entry in entries:
        case_id = str(entry["id"])
        kind = str(entry.get("kind") or "direct")
        conversation_kind = ConversationKind.DIRECT if kind == "direct" else ConversationKind.GROUP
        items = _pending_messages(entry, kind=conversation_kind)
        turn = PendingTurn(items=items)
        history = _history(entry)
        batch_history = tuple(
            HistoryMessage(
                message_id=item.message_id,
                sender_channel_user_id=item.sender_channel_user_id,
                occurred_at=item.occurred_at,
                content=item.content,
            )
            for item in items
        )
        all_messages = (*history, *batch_history)
        conjunction = conversation_kind is not ConversationKind.DIRECT
        labels = speaker_labels(
            all_messages,
            agent_id=AGENT_ID,
            conjunction_members=conjunction,
        )
        body = render_turn(
            turn,
            labels=labels,
            agent_id=AGENT_ID,
            conjunction_members=conjunction,
        )
        addressed_to = speakers_label(
            all_messages,
            agent_id=AGENT_ID,
            sender_ids=turn.sender_ids,
            conjunction_members=conjunction,
        )
        tail = turn.tail
        reason = (
            ParticipationReason.DIRECT_MESSAGE
            if conversation_kind is ConversationKind.DIRECT
            else (
                ParticipationReason.DIRECT_MENTION
                if bool(entry.get("mentioned"))
                else ParticipationReason.INTEREST_MATCH
            )
        )
        decision = ParticipationDecision(
            should_reply=True,
            reason=reason,
            message_id=tail.message_id,
            estimated_cost=1,
            confidence=1.0,
        )
        command = GenerateReplyCommand(
            conversation_id=case_id,
            message=IncomingMessage(
                message_id=tail.message_id,
                sender_channel_user_id=tail.sender_channel_user_id,
                occurred_at=tail.occurred_at,
                channel_sequence=tail.channel_sequence,
            ),
            decision=decision,
            stable=StableBlocks(
                rules=config.rules_for(conversation_kind),
                persona=config.persona,
                preferences=config.preferences,
            ),
            message_text=body,
            recent_messages=render_history(
                history,
                agent_id=AGENT_ID,
                conjunction_members=conjunction,
            ),
            addressed_to=addressed_to,
            batch_size=len(turn),
            max_chars=(
                config.proactive_max_chars
                if conversation_kind is ConversationKind.GROUP and not entry.get("mentioned")
                else config.max_chars_for(conversation_kind)
            ),
        )
        generated = await generator.generate(command)
        required = entry["must_cover"]
        required_ids = tuple(str(item["id"]) for item in required)
        coverage_error = ""
        generation_error = ""
        coverage_decisions: tuple[CoverageDecision, ...] = ()
        judge_cost = 0
        judge_retries = 0
        draft = None

        if not isinstance(generated, Ok):
            generation_error = (
                f"{type(generated.error).__name__}: {getattr(generated.error, 'message', '')}"
            )
        else:
            draft = generated.value
            if not draft.suppressed and draft.text.strip():
                try:
                    (
                        coverage_decisions,
                        judge_cost,
                        coverage_error,
                        judge_retries,
                    ) = await _judge_coverage(
                        provider,
                        model=model,
                        messages=entry["messages"],
                        required=required,
                        reply=draft.text,
                    )
                except RuntimeError as exc:
                    coverage_error = f"{type(exc).__name__}: {exc}"

        spoke = draft is not None and not draft.suppressed and bool(draft.text.strip())
        covered_ids = tuple(item.item_id for item in coverage_decisions if item.covered)
        missing_ids = tuple(item_id for item_id in required_ids if item_id not in covered_ids)
        reply_messages = (
            len(draft.parts) if spoke and draft is not None and draft.parts else int(spoke)
        )
        generation_cost = (
            pricing_for(draft.model, NOW).cost_micro_usd(draft.usage) if draft is not None else 0
        )
        cases.append(
            {
                "id": case_id,
                "kind": kind,
                "provenance": str(entry.get("provenance") or "synthetic"),
                "input_messages": entry["messages"],
                "required_items": required,
                "required_ids": required_ids,
                "covered_ids": covered_ids,
                "missing_ids": missing_ids,
                "coverage_evidence": [
                    {
                        "id": item.item_id,
                        "covered": item.covered,
                        "evidence": item.evidence,
                    }
                    for item in coverage_decisions
                ],
                "spoke": spoke,
                "reply_messages": reply_messages,
                "reply_chars": len(draft.text) if draft is not None else 0,
                "reply_parts": len(draft.parts) if draft is not None else 0,
                "reply": draft.text if draft is not None else "",
                "generation_error": generation_error,
                "judge_error": coverage_error,
                "judge_retries": judge_retries,
                "cost_micro_usd": generation_cost + judge_cost,
            }
        )

    metrics = burst_metrics(cases)
    metrics["cost_micro_usd"] = sum(int(case["cost_micro_usd"]) for case in cases)
    metrics["error_count"] = sum(
        bool(case["generation_error"]) or bool(case["judge_error"]) for case in cases
    )
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "metrics": metrics,
        "cases": cases,
    }


async def _amain(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="W5 连发覆盖评估（只读取 synthetic bursts.jsonl）")
    parser.add_argument(
        "--out",
        type=Path,
        default=ROOT / "reports" / "eval-bursts-latest.json",
    )
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 个 burst（0 = 全部）")
    parser.add_argument(
        "--case-id",
        action="append",
        default=[],
        help="只跑指定的 burst ID；可重复指定，便于重试单个失败样本",
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        type=Path,
        metavar=("BEFORE", "AFTER"),
        help="只比较两份已保存报告，不调用 LLM",
    )
    parser.add_argument("--budget-micro-usd", type=int, default=250_000)
    args = parser.parse_args(argv)
    if args.compare:
        return compare_reports(args.compare[0], args.compare[1])

    settings = get_settings()
    if not settings.deepseek_api_key:
        raise SystemExit("缺少 NEXUS_DEEPSEEK_API_KEY，无法跑评估")
    entries = load_bursts(CORPUS_PATH, limit=args.limit)
    if args.case_id:
        selected = set(args.case_id)
        entries = [entry for entry in entries if entry["id"] in selected]
        missing = selected - {str(entry["id"]) for entry in entries}
        if missing:
            raise SystemExit(f"未知 burst ID：{sorted(missing)}")
    preferences = load_preferences(settings.preference_file)
    config = AutoReplyConfig(
        agent_channel_user_id=AGENT_ID,
        persona=load_persona(settings.agent_persona_file),
        preferences=render_static(preferences),
        max_chars=settings.auto_reply_max_chars,
        group_max_chars=settings.auto_reply_group_max_chars,
        proactive_max_chars=settings.proactive_group_max_chars,
    )
    budget = EvaluationBudget(micro_usd=args.budget_micro_usd, transport_attempts=1)
    provider = BudgetedEvaluationProvider(
        DeepSeekProvider(
            settings.deepseek_api_key, default_model=settings.llm_model, max_retries=0
        ),
        budget,
    )
    generator = ReplyGenerator(
        provider,
        SystemClock(),
        ReplyGenerationConfig(model=settings.llm_model),
    )
    report = await evaluate_bursts(
        entries,
        config=config,
        generator=generator,
        provider=provider,
        model=settings.llm_model,
    )
    report["budget_reserved_micro_usd"] = budget.reserved
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    metrics = report["metrics"]
    print(f"bursts: {metrics['bursts']}")
    print(f"merged_coverage: {metrics['merged_coverage']}")
    print(f"incomplete_burst_rate: {metrics['incomplete_burst_rate']}")
    print(f"reply_per_burst: {metrics['reply_per_burst']}")
    print(f"coverage judge errors: {metrics['coverage_judge_error_count']}")
    print(f"generation errors: {metrics['generation_error_count']}")
    print(f"cost: {metrics['cost_micro_usd']} micro USD")
    print(f"report: {args.out}")
    return 1 if metrics["error_count"] else 0


def main(argv: list[str]) -> int:
    return asyncio.run(_amain(argv))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
