from __future__ import annotations

import pytest

from nexus.shared.infra.config import Settings, get_settings


def test_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.app_env == "local"
    assert settings.database_url.startswith("postgresql+asyncpg://")
    assert settings.outbox_batch_size > 0
    assert settings.auto_reply_merge_quiet_seconds == 6.0
    assert settings.auto_reply_merge_max_wait_seconds == 20.0
    assert settings.auto_reply_merge_max_messages == 5


def test_env_prefix_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_APP_ENV", "test")
    monkeypatch.setenv("NEXUS_OUTBOX_BATCH_SIZE", "7")

    settings = Settings(_env_file=None)

    assert settings.app_env == "test"
    assert settings.outbox_batch_size == 7


def test_get_settings_is_cached() -> None:
    get_settings.cache_clear()
    try:
        assert get_settings() is get_settings()
    finally:
        get_settings.cache_clear()
