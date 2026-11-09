"""集成测试的库隔离闸门。

**为什么需要这个文件**：集成测试的 fixture 用 `TRUNCATE ... CASCADE` 清库。
在它之前，测试与真实运行共用 `.env` 里的 `NEXUS_DATABASE_URL`——这意味着
"跑一次集成测试"等于"清空用户的会话、消息、决策审计"。2026-11-09 真实发生过
一次（同一个坑在文档里已经记过一次）。

规则：
* 配了 `NEXUS_TEST_DATABASE_URL` → 把它**覆盖**到 `NEXUS_DATABASE_URL`，
  集成测试全部跑在专用库上，生产库不会被碰；
* 没配 → **跳过**所有 `integration` 用例（fail-closed）。宁可少跑测试，
  也不能让"跑测试"变成破坏性操作。
"""

from __future__ import annotations

import os
import pathlib

import pytest


def _test_url() -> str:
    """环境变量优先，其次读仓库根的 `.env`（`uv run pytest` 不会自动加载它）。"""
    value = os.environ.get("NEXUS_TEST_DATABASE_URL", "").strip()
    if value:
        return value
    env_file = pathlib.Path(__file__).resolve().parents[1] / ".env"
    if not env_file.is_file():
        return ""
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("NEXUS_TEST_DATABASE_URL="):
            return line.split("=", 1)[1].strip()
    return ""


_TEST_URL = _test_url()


def pytest_configure(config: pytest.Config) -> None:
    if not _TEST_URL:
        return
    os.environ["NEXUS_DATABASE_URL"] = _TEST_URL
    # 设置可能已被其它插件缓存，清掉让 get_settings() 重新读环境变量。
    from nexus.shared.infra.config import get_settings

    clear = getattr(get_settings, "cache_clear", None)
    if callable(clear):
        clear()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if _TEST_URL:
        return
    skip = pytest.mark.skip(
        reason="NEXUS_TEST_DATABASE_URL 未配置：集成测试会 TRUNCATE 整个库，禁止对生产库运行"
    )
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)
