"""Replay one synthetic direct message against the staging API and confirm its Redis delivery."""

import asyncio
import json
import os
import time
from datetime import UTC, datetime
from uuid import uuid4

import httpx
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


async def main() -> None:
    tenant = os.environ["NEXUS_CHANNEL_TENANT_ID"]
    if tenant != "ci-staging":
        raise RuntimeError("Expected the staging tenant")
    # A real WeChat direct chat uses the sender as its conversation ID.
    conversation = "ci-tester"
    sequence = time.time_ns()
    message = f"{conversation}:{sequence}"
    group = f"ci-{uuid4().hex}"
    event = {
        "schema_version": "1.0",
        "event_id": message,
        "event_type": "message.created",
        "occurred_at": datetime.now(UTC).isoformat(),
        "scope": {"tenant_id": tenant, "workspace_id": "staging"},
        "channel": {"channel_type": "wechat_desktop", "channel_instance_id": "ci-stage"},
        "conversation": {"conversation_id": conversation, "kind": "direct"},
        "message": {"message_id": message, "channel_sequence": sequence},
        "sender": {"channel_user_id": conversation},
        "mentions": [{"kind": "user", "channel_user_id": "ci-agent"}],
        "content_parts": [{"type": "text", "text": "能收到这条测试消息吗？"}],
        "idempotency_key": message,
    }
    engine = create_async_engine(os.environ["NEXUS_DATABASE_URL"])
    redis = Redis.from_url(os.environ["NEXUS_REDIS_URL"], decode_responses=True)
    stream = "nexus.events"
    try:
        async with engine.connect() as db:
            if await db.scalar(text("select current_database()")) != "nexus_stage":
                raise RuntimeError("Expected the staging database")
        if await redis.get("nexus:staging-marker") != tenant:
            raise RuntimeError("Expected a dedicated staging Redis instance")
        await redis.xgroup_create(stream, group, id="$", mkstream=True)
        try:
            headers = {"Authorization": "Bearer " + os.environ["NEXUS_INTERNAL_API_TOKEN"]}
            async with httpx.AsyncClient(
                base_url="http://127.0.0.1:18000", headers=headers, trust_env=False
            ) as client:
                for duplicate in (False, True):
                    reply = await client.post("/internal/events", json=event)
                    reply.raise_for_status()
                    if reply.json()["duplicate"] is not duplicate:
                        raise RuntimeError("Event deduplication failed")
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                batches = await redis.xreadgroup(group, "dry", {stream: ">"}, block=1000)
                for _, entries in batches:
                    for entry, fields in entries:
                        payload = json.loads(fields["payload"])
                        if (
                            fields["type"] != "response.ready"
                            or payload.get("conversation_id") != conversation
                        ):
                            continue
                        if payload["content_parts"][0]["text"] != "收到测试消息。":
                            raise RuntimeError("Unexpected model reply")
                        if await redis.xack(stream, group, entry) != 1:
                            raise RuntimeError("Redis acknowledgement failed")
                        async with engine.connect() as db:
                            for sql in (
                                "SELECT count(*) FROM messages WHERE message_id=:id",
                                "SELECT count(*) FROM chat_actions WHERE target_message_id=:id",
                                "SELECT count(*) FROM outbox WHERE event_type='response.ready' "
                                "AND payload->>'response_id'=:response",
                            ):
                                count = await db.scalar(
                                    text(sql), {"id": message, "response": payload["response_id"]}
                                )
                                if count != 1:
                                    raise RuntimeError(f"Unexpected count {count} for {sql}")
                        print(f"Accepted once, one decision, one Outbox row, one ACK: {message}")
                        return
            raise RuntimeError(f"No matching response before timeout for {message}")
        finally:
            await redis.xgroup_destroy(stream, group)
    finally:
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
