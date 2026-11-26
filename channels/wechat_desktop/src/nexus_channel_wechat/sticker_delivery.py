"""Durable channel-side state for native sticker sends."""

from __future__ import annotations

import json
import logging
import time
from typing import cast

from redis import Redis, RedisError
from redis.client import Pipeline
from redis.exceptions import LockError

from nexus_channel_wechat.sender import OutboundSender, SendResult

LOGGER = logging.getLogger(__name__)
DAY = 24 * 3600
RECEIPT_RETENTION = 35 * DAY


class StickerDeliveryJournal:
    def __init__(self, redis: Redis, *, tenant: str, instance: str, daily_limit: int) -> None:
        self._redis = redis
        self._scope = f"{tenant}:{instance}"
        self._daily_limit = daily_limit

    @property
    def receipts_key(self) -> str:
        return f"nexus:sticker:confirmed:{self._scope}"

    @property
    def replies_key(self) -> str:
        return f"nexus:reply:confirmed:{self._scope}"

    def record_reply(self, response_id: str, conversation: str) -> None:
        if not response_id:
            return
        try:
            pipe = self._redis.pipeline()
            self._queue_reply_receipt(pipe, response_id, conversation, time.time())
            pipe.execute()
        except RedisError:
            LOGGER.exception("reply.receipt_write_failed response_id=%s", response_id)

    def send(
        self, sender: OutboundSender, *, part_key: str, conversation: str, md5: str
    ) -> SendResult:
        if not part_key:
            return SendResult(ok=False, declined=True, detail="sticker_part_id_missing")
        key = f"nexus:sticker:part:{self._scope}:{part_key}"
        lock = self._redis.lock(f"nexus:sticker:lock:{self._scope}:{md5}", timeout=60)
        try:
            if not lock.acquire(blocking=False):
                return SendResult(ok=False, skipped=True, detail="sticker_admission_busy")
            try:
                return self._send_locked(sender, key, part_key, conversation, md5)
            finally:
                try:
                    lock.release()
                except LockError:
                    LOGGER.warning("sticker.delivery_lock_lost part=%s", part_key)
        except RedisError:
            LOGGER.exception("sticker.delivery_store_unavailable part=%s", part_key)
            return SendResult(ok=False, skipped=True, detail="sticker_delivery_store_unavailable")

    def _send_locked(
        self, sender: OutboundSender, key: str, part_key: str, conversation: str, md5: str
    ) -> SendResult:
        prior = self._redis.get(key)
        if prior in {"confirmed", "simulated"}:
            return SendResult(ok=True, dry_run=prior == "simulated", detail="sticker_already_done")
        if prior == "not_sent":
            return SendResult(ok=False, declined=True, detail="sticker_already_declined")
        if prior in {"in_flight", "unknown"}:
            if prior == "in_flight":
                self._redis.set(key, "unknown", keepttl=True)
            return SendResult(ok=False, retryable=False, detail="sticker_previous_attempt_unknown")
        if not self._within_limits(conversation, md5):
            self._redis.set(key, "not_sent", ex=RECEIPT_RETENTION)
            return SendResult(ok=False, declined=True, detail="sticker_delivery_frequency")
        # Persist the intent before touching the UI. If the worker exits after clicking,
        # a replay can safely leave the prior attempt unresolved instead of clicking again.
        if not self._redis.set(key, "in_flight", ex=RECEIPT_RETENTION, nx=True):
            return SendResult(ok=False, skipped=True, detail="sticker_attempt_already_claimed")
        try:
            result = sender.send_sticker(conversation, md5)
        except Exception:
            LOGGER.exception("sticker.delivery_exception part=%s", part_key)
            result = SendResult(ok=False, retryable=False, detail="sticker_delivery_exception")
        if result.ok and not result.dry_run and not result.confirmed:
            result = SendResult(ok=False, retryable=False, detail="sticker_send_unconfirmed")
        if result.ok and not result.dry_run:
            now = time.time()
            member = json.dumps([part_key, conversation, md5], separators=(",", ":"))
            pipe = self._redis.pipeline()
            pipe.set(key, "confirmed", ex=RECEIPT_RETENTION)
            pipe.zadd(self.receipts_key, {member: now})
            pipe.zremrangebyscore(self.receipts_key, "-inf", now - RECEIPT_RETENTION)
            pipe.expire(self.receipts_key, RECEIPT_RETENTION)
            self._queue_reply_receipt(pipe, part_key.rsplit("#", 1)[0], conversation, now)
            pipe.execute()
        elif result.ok:
            self._redis.set(key, "simulated", ex=RECEIPT_RETENTION)
        elif result.declined:
            self._redis.set(key, "not_sent", ex=RECEIPT_RETENTION)
        elif result.skipped or result.retryable:
            self._redis.delete(key)
        else:
            self._redis.set(key, "unknown", ex=RECEIPT_RETENTION)
        return result

    def _queue_reply_receipt(
        self, pipe: Pipeline, response_id: str, conversation: str, now: float
    ) -> None:
        for key in (self.replies_key, f"{self.replies_key}:{conversation}"):
            pipe.zadd(key, {response_id: now}, nx=True)
            pipe.zremrangebyscore(key, "-inf", now - RECEIPT_RETENTION)
            pipe.expire(key, RECEIPT_RETENTION)

    def _within_limits(self, conversation: str, md5: str) -> bool:
        now = time.time()
        rows = self._redis.zrangebyscore(self.receipts_key, now - DAY, "+inf", withscores=True)
        uses = [
            (chat, at)
            for member, at in cast("list[tuple[str, float]]", rows)
            for _, chat, sticker in [json.loads(member)]
            if sticker == md5
        ]
        if self._daily_limit > 0 and len(uses) >= self._daily_limit:
            return False
        local = [at for chat, at in uses if chat == conversation and at > now - 3600]
        return len(local) < 2 and all(at <= now - 300 for at in local)
