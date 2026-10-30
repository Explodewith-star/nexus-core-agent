"""回放 fixtures。

默认 dry：只做 Schema 校验与领域映射，不连数据库、不启动服务。
指定 ``--url`` 时逐条 POST 到运行中的服务。

用法::

    uv run python scripts/replay_fixtures.py
    uv run python scripts/replay_fixtures.py --url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = ROOT / "tests" / "fixtures"

sys.path.insert(0, str(ROOT / "src"))

from nexus.contracts.canonical_event import CanonicalEvent  # noqa: E402
from nexus.modules.conversation.interface.mapping import to_command  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="回放 CanonicalEvent fixtures")
    parser.add_argument("--url", default="", help="运行中的服务地址；留空则只做本地校验")
    parser.add_argument("--repeat", type=int, default=1, help="每个 fixture 投递次数（验证幂等）")
    args = parser.parse_args(argv)

    paths = sorted(FIXTURE_DIR.glob("*.json"))
    if not paths:
        print("未找到 fixture", file=sys.stderr)
        return 2

    failures = 0
    for path in paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        try:
            event = CanonicalEvent.model_validate(payload)
        except Exception as exc:
            print(f"[FAIL] {path.name}: 契约校验失败 -> {exc}")
            failures += 1
            continue

        command = to_command(event)
        if not args.url:
            print(
                f"[OK]   {path.name}: event={event.event_type.value} "
                f"conversation={command.record.conversation_id} "
                f"idempotency={command.record.idempotency_key}"
            )
            continue

        for attempt in range(1, args.repeat + 1):
            response = httpx.post(
                f"{args.url.rstrip('/')}/internal/events", json=payload, timeout=15
            )
            outcome = (
                response.json()
                if response.headers.get("content-type", "").startswith("application/json")
                else response.text
            )
            print(f"[{response.status_code}] {path.name} attempt={attempt} -> {outcome}")
            if response.status_code >= 400:
                failures += 1

    print(f"\n完成：{len(paths)} 个 fixture，失败 {failures} 条")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
