"""Pure checks for W5 burst-evaluation parsing and aggregate metrics."""

from __future__ import annotations

import json
import runpy
from pathlib import Path
from typing import Any, cast

import pytest

from nexus.shared.application.llm import LlmResponse, LlmUsage

ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = runpy.run_path(str(ROOT / "scripts" / "eval_bursts.py"))
burst_metrics = cast(Any, _SCRIPT["burst_metrics"])
load_bursts = cast(Any, _SCRIPT["load_bursts"])
parse_coverage = cast(Any, _SCRIPT["parse_coverage"])
compare_reports = cast(Any, _SCRIPT["compare_reports"])
judge_coverage = cast(Any, _SCRIPT["_judge_coverage"])


def _case(
    *,
    required: tuple[str, ...],
    covered: tuple[str, ...],
    missing: tuple[str, ...],
    spoke: bool = True,
    replies: int = 1,
    judge_error: str = "",
) -> dict[str, Any]:
    return {
        "required_ids": required,
        "covered_ids": covered,
        "missing_ids": missing,
        "spoke": spoke,
        "reply_messages": replies if spoke else 0,
        "judge_error": judge_error,
        "generation_error": "",
    }


def test_parse_coverage_accepts_only_known_unique_ids() -> None:
    decisions = parse_coverage(
        '{"items":['
        '{"id":"disk","covered":true,"evidence":"df -h"},'
        '{"id":"cleanup","covered":true,"evidence":"logrotate"},'
        '{"id":"verify","covered":false,"evidence":""}'
        "]}",
        ("disk", "cleanup", "verify"),
        reply="先用 df -h 看磁盘，再用 logrotate 清理。",
    )
    assert tuple(item.item_id for item in decisions if item.covered) == ("disk", "cleanup")


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        '{"covered":["disk"]}',
        '{"items":"disk"}',
        '{"items":[{"id":"unknown","covered":false,"evidence":""}]}',
        '{"items":[{"id":"disk","covered":true,"evidence":"df"}]}',
        '{"items":[{"id":"disk","covered":true,"evidence":"not in reply"},'
        '{"id":"cleanup","covered":false,"evidence":""}]}',
    ],
)
def test_parse_coverage_rejects_malformed_or_unknown_output(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_coverage(raw, ("disk", "cleanup"), reply="df -h")


async def test_coverage_judge_retries_invalid_json_once_and_counts_both_calls() -> None:
    class FakeProvider:
        def __init__(self) -> None:
            self.calls = 0
            self.responses = [
                LlmResponse(text="", model="deepseek-flash", usage=LlmUsage()),
                LlmResponse(
                    text='{"items":[{"id":"q1","covered":true,"evidence":"answer"}]}',
                    model="deepseek-flash",
                    usage=LlmUsage(),
                ),
            ]

        async def complete(self, _request: object) -> LlmResponse:
            self.calls += 1
            return self.responses.pop(0)

    provider = FakeProvider()
    covered, cost, error, retries = await judge_coverage(
        cast(Any, provider),
        model="deepseek-flash",
        messages=({"from": "bob", "text": "question"},),
        required=({"id": "q1", "text": "answer this"},),
        reply="Here is the answer.",
    )

    assert tuple(item.item_id for item in covered if item.covered) == ("q1",)
    assert cost == 0
    assert error == ""
    assert retries == 1
    assert provider.calls == 2


def test_burst_metrics_include_missing_subquestions_and_reply_parts() -> None:
    report = burst_metrics(
        [
            _case(
                required=("disk", "cleanup"),
                covered=("disk",),
                missing=("cleanup",),
                replies=2,
            ),
            _case(
                required=("service", "database"),
                covered=("service", "database"),
                missing=(),
                replies=1,
            ),
        ]
    )

    assert report["merged_coverage"] == 0.75
    assert report["incomplete_burst_rate"] == 0.5
    assert report["reply_per_burst"] == 1.5
    assert report["coverage_judge_error_count"] == 0


def test_no_reply_counts_as_zero_coverage_and_zero_physical_replies() -> None:
    report = burst_metrics(
        [
            _case(
                required=("q1", "q2"),
                covered=(),
                missing=("q1", "q2"),
                spoke=False,
                replies=0,
            )
        ]
    )

    assert report["merged_coverage"] == 0.0
    assert report["incomplete_burst_rate"] == 1.0
    assert report["reply_per_burst"] == 0.0


def test_judge_error_makes_coverage_unavailable_not_success_shaped() -> None:
    report = burst_metrics(
        [
            _case(
                required=("q1",),
                covered=(),
                missing=("q1",),
                judge_error="invalid json",
            )
        ]
    )

    assert report["merged_coverage"] is None
    assert report["incomplete_burst_rate"] is None
    assert report["coverage_judge_error_count"] == 1


def test_burst_corpus_has_multiple_messages_and_requirements() -> None:
    cases = load_bursts(ROOT / "tests" / "eval" / "corpus" / "bursts.jsonl")

    assert len(cases) >= 5
    assert all(2 <= len(case["messages"]) <= 5 for case in cases)
    assert all(case["must_cover"] for case in cases)


def test_burst_limit_is_applied_after_validation() -> None:
    cases = load_bursts(
        ROOT / "tests" / "eval" / "corpus" / "bursts.jsonl",
        limit=2,
    )

    assert len(cases) == 2


def test_compare_reports_shows_metric_and_case_deltas(tmp_path: Path, capsys: Any) -> None:
    before = {
        "metrics": {
            "merged_coverage": 0.5,
            "incomplete_burst_rate": 0.5,
            "reply_per_burst": 2.0,
            "error_count": 0,
        },
        "cases": [
            {
                "id": "b01",
                "covered_ids": ["q1"],
                "missing_ids": ["q2"],
                "reply_messages": 2,
                "generation_error": "",
                "judge_error": "",
            }
        ],
    }
    after = {
        "metrics": {
            "merged_coverage": 1.0,
            "incomplete_burst_rate": 0.0,
            "reply_per_burst": 1.0,
            "error_count": 0,
        },
        "cases": [
            {
                "id": "b01",
                "covered_ids": ["q1", "q2"],
                "missing_ids": [],
                "reply_messages": 1,
                "generation_error": "",
                "judge_error": "",
            }
        ],
    }
    before_path = tmp_path / "before.json"
    after_path = tmp_path / "after.json"
    before_path.write_text(json.dumps(before), encoding="utf-8")
    after_path.write_text(json.dumps(after), encoding="utf-8")

    assert compare_reports(before_path, after_path) == 0
    output = capsys.readouterr().out
    assert "merged_coverage: 0.5 -> 1.0" in output
    assert "missing ['q2'] -> []" in output
