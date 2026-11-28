"""Verify the configured data services and the authenticated API after a release."""

import asyncio
import os
import sys

import httpx
from check_data_services import check_services


async def main(port: int) -> None:
    if not await check_services(os.environ["NEXUS_DATABASE_URL"], os.environ["NEXUS_REDIS_URL"]):
        raise RuntimeError("Data service authentication failed")
    token = os.environ["NEXUS_INTERNAL_API_TOKEN"]
    if len(token) < 32:
        raise RuntimeError("Missing internal API token")
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
        health = await client.get("/health")
        health.raise_for_status()
        if health.json()["status"] != "ok":
            raise RuntimeError("API health failed")
        for path in ("/internal/stats", "/internal/tasks/backlog"):
            response = await client.get(
                path,
                params={"tenant_id": os.environ.get("NEXUS_CHANNEL_TENANT_ID", "t1")},
                headers={"Authorization": f"Bearer {token}"},
            )
            response.raise_for_status()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1])))
