"""检查仓库内 Markdown 相对链接是否都能解析到真实文件。

为什么需要它：文档分文件夹之后，链接是**唯一**会静默烂掉的东西——
CI 不跑 Markdown，ruff 也不看 `.md`，一条 `../docs/…` 少一级只会让
点开链接的人看到一个 404。所以把它做成一条可执行检查。

约定（与 `.github/copilot-instructions.md` 对齐）：

* ``.github/`` 下的 Markdown 里的相对链接按**仓库根**解析——那份指令文件
  就是根相对写法（`docs/...`、`README.md`），而它自己住在 ``.github/`` 下，
  按文件位置解析会全部误报；
* 其余相对链接按**所在文件目录**解析；
* 外链（``http`` / ``mailto``）与纯锚点（``#xxx``）不检查。

用法::

    uv run python scripts/check_doc_links.py            # 失败返回 1
    uv run python scripts/check_doc_links.py --verbose  # 打印每条链接
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

#: 这些目录里的 Markdown 不是我们的文档（第三方包 / 构建产物）。
_SKIP_DIRS = {
    ".git",
    ".venv",
    ".state",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
}

_LINK = re.compile(r"\]\((?P<target>[^)\s]+?)(?P<anchor>#[^)]*)?\)")


def _markdown_files(root: Path) -> list[Path]:
    out: list[Path] = []
    for path in root.rglob("*.md"):
        if any(part in _SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        out.append(path)
    return sorted(out)


def _resolve(root: Path, source: Path, target: str) -> Path:
    """按上文约定把链接目标解析成绝对路径。"""
    if ".github" in source.relative_to(root).parts:
        return root / target
    return source.parent / target


def check(root: Path, *, verbose: bool = False) -> list[tuple[Path, str]]:
    broken: list[tuple[Path, str]] = []
    total = 0
    for source in _markdown_files(root):
        text = source.read_text(encoding="utf-8")
        for match in _LINK.finditer(text):
            target = match.group("target")
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            if target.startswith("#"):
                continue
            total += 1
            if not _resolve(root, source, target).exists():
                broken.append((source, target))
            elif verbose:
                print(f"  ok  {source.relative_to(root)} -> {target}")
    print(f"本地 Markdown 链接 {total} 条，失效 {len(broken)} 条")
    for source, target in broken:
        print(f"  失效  {source.relative_to(root)} -> {target}")
    return broken


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查 Markdown 相对链接")
    parser.add_argument("--verbose", action="store_true", help="逐条打印解析成功的链接")
    parser.add_argument(
        "root",
        nargs="?",
        default=str(Path(__file__).resolve().parents[1]),
        help="仓库根（默认取本脚本的上一级）",
    )
    args = parser.parse_args(argv)
    broken = check(Path(args.root).resolve(), verbose=args.verbose)
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
