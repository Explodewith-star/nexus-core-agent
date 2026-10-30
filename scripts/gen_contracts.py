"""由 JSON Schema 生成 pydantic 模型。

生成区：src/nexus/contracts/（禁止手工修改）

用法::

    uv run python scripts/gen_contracts.py           # 生成
    uv run python scripts/gen_contracts.py --check   # 只检查漂移，CI 使用

两个刻意的实现决策：

1. **显式锁定 formatter**（``--formatters ruff-format``）。datamodel-codegen 的
   默认 formatter 历史上在 ``black,isort`` 与 ``builtin`` 之间切换过，不锁定会
   让生成结果随依赖版本漂移。

2. **自己实现 --check，不用 codegen 自带的 --check**。后者比较未规范化的字节流，
   在 Windows 上会因 CRLF/LF 差异产生假失败。这里统一规范换行后再比较。
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_DIR = ROOT / "contracts"
OUT_DIR = ROOT / "src" / "nexus" / "contracts"

#: 源 Schema 文件名 -> 生成模块名（保持稳定，避免 codegen 自动命名漂移）
SCHEMAS: dict[str, str] = {
    "canonical-event": "canonical_event",
    "canonical-response": "canonical_response",
    "channel-capability": "channel_capability",
}


def normalize(text: str) -> str:
    """统一换行符为 LF，并去掉尾部多余空行。"""
    unified = text.replace("\r\n", "\n").replace("\r", "\n")
    return unified.rstrip() + "\n"


def ruff_format_file(path: Path) -> None:
    """用仓库 ruff 配置格式化文件。

    不能用 ``--stdin-filename``：它不会向上查找 pyproject.toml，会回退到
    默认 line-length(88)。因此临时文件必须落在仓库内，让 ruff 能发现配置。
    也不能依赖 datamodel-codegen 的 ``--formatters ruff-format``，原因同上。
    """
    subprocess.run(
        ["ruff", "format", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )


def read_normalized(path: Path) -> str:
    return normalize(path.read_bytes().decode("utf-8"))


def generate_to(name: str, target: Path) -> int:
    schema = SCHEMA_DIR / f"{name}.schema.json"
    if not schema.is_file():
        print(f"[gen_contracts] 缺少源文件：{schema}", file=sys.stderr)
        return 2

    cmd = [
        "datamodel-codegen",
        "--input",
        str(schema),
        "--input-file-type",
        "jsonschema",
        "--output",
        str(target),
        "--output-model-type",
        "pydantic_v2.BaseModel",
        "--target-python-version",
        "3.12",
        "--use-standard-collections",
        "--use-union-operator",
        "--disable-timestamp",
        "--use-field-description",
        # builtin 是确定性格式化器，不依赖外部工具版本
        "--formatters",
        "builtin",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        print(f"[gen_contracts] {name} 生成失败：{result.stderr[-800:]}", file=sys.stderr)
        return result.returncode

    ruff_format_file(target)
    target.write_bytes(normalize(target.read_bytes().decode("utf-8")).encode("utf-8"))
    return 0


def check_one(name: str, module: str) -> bool:
    current_path = OUT_DIR / f"{module}.py"
    if not current_path.is_file():
        print(f"[gen_contracts] 缺少生成物：{current_path.name}", file=sys.stderr)
        return False

    # 临时目录必须位于仓库内：ruff 需要向上找到 pyproject.toml，
    # 否则会用默认 line-length 并产生完全不同的换行结果。
    tmp_dir = ROOT / ".codegen_tmp"
    tmp_dir.mkdir(exist_ok=True)
    fresh_path = tmp_dir / f"{module}.py"
    try:
        if generate_to(name, fresh_path) != 0:
            return False
        current = read_normalized(current_path)
        fresh = read_normalized(fresh_path)
    finally:
        fresh_path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            tmp_dir.rmdir()

    if current == fresh:
        return True

    diff = difflib.unified_diff(
        current.splitlines(keepends=True),
        fresh.splitlines(keepends=True),
        fromfile=f"{current_path.name}（工作区）",
        tofile=f"{current_path.name}（Schema 生成）",
        n=2,
    )
    print("".join(list(diff)[:40]), file=sys.stderr)
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成契约类型")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只检查生成物是否与 Schema 同步（CI 用），不同步则返回非 0",
    )
    args = parser.parse_args(argv)

    OUT_DIR.mkdir(parents=True, exist_ok=True)

    if args.check:
        failed = [name for name, module in SCHEMAS.items() if not check_one(name, module)]
        if failed:
            print(
                f"[gen_contracts] 漂移：{', '.join(failed)}。"
                "请运行 `uv run python scripts/gen_contracts.py` 重新生成。",
                file=sys.stderr,
            )
            return 1
        print(f"[gen_contracts] OK（{len(SCHEMAS)} 个契约均与 Schema 一致）")
        return 0

    failures: list[str] = []
    for name, module in SCHEMAS.items():
        print(f"[gen_contracts] 生成 {name} -> {module}.py")
        if generate_to(name, OUT_DIR / f"{module}.py") != 0:
            failures.append(name)

    if failures:
        print(f"[gen_contracts] 失败：{', '.join(failures)}", file=sys.stderr)
        return 1
    print("[gen_contracts] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
