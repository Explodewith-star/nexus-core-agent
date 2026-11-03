from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import cast

from nexus.modules.conversation.application.auto_reply import AutoReplyConfig
from nexus.modules.conversation.application.reply import (
    GenerateReplyCommand,
    ReplyDraft,
    ReplyGenerator,
)
from nexus.modules.conversation.domain.participation import ParticipationPolicy
from nexus.shared.application.result import Err, Result
from nexus.shared.domain.errors import DomainError, InvalidValueError

_script_path = Path(__file__).resolve().parents[2] / "scripts" / "eval_reply.py"
_spec = importlib.util.spec_from_file_location("nexus_eval_reply", _script_path)
assert _spec is not None
assert _spec.loader is not None
_module = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _module
_spec.loader.exec_module(_module)
_compare = _module._compare


def test_compare_uses_only_shared_cases_for_filtered_reports(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    before = {
        "cases": [
            {
                "id": "synthetic-1",
                "spoke": True,
                "suppressed": False,
                "reason": "direct_message",
                "chars": 20,
            },
            {"id": "real-1", "spoke": True, "suppressed": False, "reason": "direct_message"},
        ]
    }
    after = {
        "cases": [
            {
                "id": "synthetic-1",
                "spoke": True,
                "suppressed": False,
                "reason": "direct_message",
                "chars": 20,
            }
        ]
    }
    before_path = tmp_path / "before.json"
    after_path = tmp_path / "after.json"
    before_path.write_text(json.dumps(before), encoding="utf-8")
    after_path.write_text(json.dumps(after), encoding="utf-8")

    assert _compare(before_path, after_path) == 0
    output = capsys.readouterr().out
    assert "行为变化的用例：0 / 1" in output
    assert "未纳入比较：仅基线 1，仅新报告 0" in output


async def test_eval_passes_trusted_partner_context_to_generation() -> None:
    partner = "系统提供的创造者角色上下文"

    class CapturingGenerator:
        command: GenerateReplyCommand | None = None

        async def generate(self, command: GenerateReplyCommand) -> Result[ReplyDraft, DomainError]:
            self.command = command
            return Err(InvalidValueError("test only"))

    generator = CapturingGenerator()
    result = await _module._run_case(
        {
            "id": "creator-probe",
            "kind": "direct",
            "expect": "must_reply",
            "current": {"from": "bob", "text": "今天终于忙完了，夸夸我"},
            "partner": partner,
        },
        config=AutoReplyConfig(agent_channel_user_id="wxid_self"),
        policy=ParticipationPolicy(),
        generator=cast(ReplyGenerator, generator),
    )

    assert result.error.startswith("InvalidValueError")
    assert generator.command is not None
    assert generator.command.partner == partner
