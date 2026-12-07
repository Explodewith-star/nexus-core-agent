"""Connect directly to a local platform or its SSH port forward."""

from urllib.parse import urlsplit

import httpx


def platform_client(url: str, *, timeout_seconds: float) -> httpx.Client:
    local = urlsplit(url).hostname in {"127.0.0.1", "localhost", "::1"}
    return httpx.Client(timeout=timeout_seconds, trust_env=not local)
