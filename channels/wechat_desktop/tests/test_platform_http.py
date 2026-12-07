from unittest.mock import Mock

import pytest

from nexus_channel_wechat import platform_http


@pytest.mark.parametrize(
    ("url", "trust_env"),
    [
        ("http://127.0.0.1:8000", False),
        ("http://localhost:8000", False),
        ("http://[::1]:8000", False),
        ("https://nexus.test", True),
    ],
)
def test_platform_client_only_bypasses_proxies_for_loopback(
    monkeypatch: pytest.MonkeyPatch, url: str, trust_env: bool
) -> None:
    client = Mock()
    factory = Mock(return_value=client)
    monkeypatch.setattr(platform_http.httpx, "Client", factory)

    assert platform_http.platform_client(url, timeout_seconds=2.0) is client
    factory.assert_called_once_with(timeout=2.0, trust_env=trust_env)
