"""用真实形态的 fixture 反向校验契约与映射层（不需要数据库）。

这一层测试的作用：**让 contracts/ 变成"待验证的假设"而不是"写死的真理"**。
fixture 通不过时，先怀疑 Schema，而不是改 fixture。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from nexus.contracts.canonical_event import CanonicalEvent
from nexus.modules.conversation.interface.mapping import to_command

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures"
FIXTURES = sorted(FIXTURE_DIR.glob("*.json"))


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def test_fixture_set_is_complete() -> None:
    assert len(FIXTURES) == 5, [path.name for path in FIXTURES]


@pytest.mark.parametrize("path", FIXTURES, ids=lambda path: path.stem)
def test_fixture_matches_canonical_event_schema(path: Path) -> None:
    event = CanonicalEvent.model_validate(_load(path))

    assert event.schema_version == "1.0"
    assert event.idempotency_key


@pytest.mark.parametrize("path", FIXTURES, ids=lambda path: path.stem)
def test_fixture_maps_to_domain_command(path: Path) -> None:
    event = CanonicalEvent.model_validate(_load(path))

    command = to_command(event)

    assert command.record.conversation_id == event.conversation.conversation_id
    assert command.scope.channel_instance_id == event.channel.channel_instance_id
    assert command.record.idempotency_key == event.idempotency_key
    if event.event_type.value == "message.created":
        assert command.message is not None
        assert command.message.message_id == event.message.message_id
    else:
        assert command.message is None
