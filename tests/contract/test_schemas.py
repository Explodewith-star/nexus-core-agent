"""契约层测试：Schema 自身合法、本地引用可解析、生成物可导入。"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

CONTRACTS_DIR = Path(__file__).resolve().parents[2] / "contracts"

SCHEMAS = ("canonical-event", "canonical-response", "channel-capability")

GENERATED = (
    ("canonical-event", "canonical_event"),
    ("canonical-response", "canonical_response"),
    ("channel-capability", "channel_capability"),
)


def _load(name: str) -> dict[str, Any]:
    path = CONTRACTS_DIR / f"{name}.schema.json"
    return json.loads(path.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


@pytest.mark.parametrize("name", SCHEMAS)
def test_schema_is_valid_2020_12(name: str) -> None:
    doc = _load(name)

    assert doc["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    Draft202012Validator.check_schema(doc)


@pytest.mark.parametrize("name", SCHEMAS)
def test_local_refs_resolve(name: str) -> None:
    doc = _load(name)
    defs = set(doc.get("$defs", {}))
    broken: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if (
                isinstance(ref, str)
                and ref.startswith("#/$defs/")
                and ref.removeprefix("#/$defs/") not in defs
            ):
                broken.append(ref)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(doc)

    assert broken == []


@pytest.mark.parametrize(("name", "module"), GENERATED)
def test_generated_models_importable(name: str, module: str) -> None:
    mod = importlib.import_module(f"nexus.contracts.{module}")

    assert mod.__name__.endswith(module), name
