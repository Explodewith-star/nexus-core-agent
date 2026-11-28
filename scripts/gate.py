"""本地全量闸门。

本地和 Jenkins 共用快速检查。完整检查额外创建作业专用的 PostgreSQL 和 Redis。

与 pre-commit 的分工：
- pre-commit 在每次提交时跑快速钩子（只检查改动文件）
- 本脚本在「提交前 / 合并前 / 发版前」跑全量检查（含需要 Docker 的集成测试）

用法::

    uv run python scripts/gate.py              # 不含集成测试
    uv run python scripts/gate.py --full       # 含集成测试（需要 Docker）
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 每步是 (显示名, 传给 `python` 的参数)。脚本用相对路径，库用 -m。
FAST_STEPS: tuple[tuple[str, Sequence[str]], ...] = (
    ("ruff format", ("-m", "ruff", "format", "--force-exclude", "--check")),
    ("ruff check", ("-m", "ruff", "check", "--force-exclude")),
    ("import contracts", ("scripts/lint_imports.py",)),
    ("contracts drift", ("scripts/gen_contracts.py", "--check")),
    ("mypy", ("-m", "mypy")),
    ("unit + contract", ("-m", "pytest", "tests/unit", "tests/contract")),
)

INTEGRATION_STEP: tuple[str, Sequence[str]] = (
    "integration",
    ("scripts/ci_integration.py",),
)


@dataclass(frozen=True)
class StepResult:
    name: str
    exit_code: int
    seconds: float

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


def _run(name: str, args: Sequence[str]) -> StepResult:
    print(f"\n=== {name} ===", flush=True)
    started = time.perf_counter()
    completed = subprocess.run([sys.executable, *args], check=False, cwd=ROOT)
    return StepResult(
        name=name,
        exit_code=completed.returncode,
        seconds=time.perf_counter() - started,
    )


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")

    steps = list(FAST_STEPS)
    if "--full" in argv:
        steps.append(INTEGRATION_STEP)

    results: list[StepResult] = []
    for name, args in steps:
        result = _run(name, args)
        results.append(result)
        if not result.ok:
            break

    print("\n" + "=" * 60)
    for result in results:
        mark = "PASS" if result.ok else "FAIL"
        print(f"{mark:4} {result.name:22}{result.seconds:7.1f}s")
    for name, _ in steps[len(results) :]:
        print(f"SKIP {name:22}{'':7}  (前置步骤失败)")

    failed = [result for result in results if not result.ok]
    if failed:
        print(f"\n闸门失败：{failed[0].name} (exit={failed[0].exit_code})")
        return failed[0].exit_code or 1
    print(f"\n闸门全部通过（{len(results)} 步）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
