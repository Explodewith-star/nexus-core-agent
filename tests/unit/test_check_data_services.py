"""The channel launcher must not inherit the platform's database requirement."""

from pathlib import Path
from runpy import run_path
from unittest.mock import AsyncMock, Mock

import pytest

PROBE = Path(__file__).resolve().parents[2] / "scripts" / "check_data_services.py"


def test_channel_check_uses_only_channel_redis_and_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = run_path(str(PROBE))["check_channel"]
    env = check.__globals__
    postgres = AsyncMock(return_value=False)
    redis = AsyncMock(return_value=True)
    platform = AsyncMock(return_value=True)
    tunnel = Mock(return_value=True)
    monkeypatch.setitem(env, "load_channel_env", Mock())
    monkeypatch.setitem(env, "ensure_tunnel", tunnel)
    monkeypatch.setitem(env, "check_postgres", postgres)
    monkeypatch.setitem(env, "check_redis", redis)
    monkeypatch.setitem(env, "check_platform", platform)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("NEXUS_CHANNEL_SINK", raising=False)
    monkeypatch.setenv("NEXUS_REDIS_URL", "redis://localhost:6380/0")
    monkeypatch.setenv("NEXUS_CHANNEL_REDIS_URL", "redis://localhost:16380/0")
    monkeypatch.setenv("NEXUS_CHANNEL_PLATFORM_URL", "http://127.0.0.1:8080")

    assert check(check_only=True) == 0
    tunnel.assert_called_once_with((16380,), check_only=True)
    redis.assert_awaited_once_with("redis://localhost:16380/0")
    platform.assert_awaited_once_with("http://127.0.0.1:8080")
    postgres.assert_not_awaited()
