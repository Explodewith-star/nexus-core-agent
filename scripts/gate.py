"""本地全量闸门。

托管 CI 不可用（见技术债 TD-6：Gitee Go 的 build@python 上限 Python 3.9，
且共享 runner 无 Docker），本脚本是「本地 CI」：把原先写在 .workflow/ci.yml
里的检查全部落地成一条命令，避免靠人记忆而漏项。

与 pre-commit 的分工：
- pre-commit 在每次提交时跑快速钩子（只检查改动文件）
- 本脚本在「提交前 / 合并前 / 发版前」跑全量检查（含需要 Docker 的集成测试）

用法::

    uv run python scripts/gate.py              # 不含集成测试
    uv run python scripts/gate.py --full       # 含集成测试（需 docker compose up -d）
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
    # 排除 live：真实 LLM 要花钱且不稳定，只做人工验收，不进自动闸门
    ("-m", "pytest", "tests/integration", "-m", "integration and not live"),
)

#: 集成测试与真实运行共用同一个库，用例只在开头 TRUNCATE，跑完会留下
#: ``outbox``/``chat_actions`` 里的构造数据。残留的 ``response.ready``
#: 会被 relay 发布、通道消费后**真的去发**（`uia` 后端会打开会话打字），
#: 所以在闸门末尾清一次，把"跑完 gate 之后的库状态"变成确定的空。
CLEANUP_STEP: tuple[str, Sequence[str]] = ("db cleanup", ("scripts/db_clean.py",))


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
        steps.append(CLEANUP_STEP)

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
