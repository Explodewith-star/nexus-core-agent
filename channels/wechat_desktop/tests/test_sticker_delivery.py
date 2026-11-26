from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from nexus_channel_wechat.consumer import CLAIM_IDLE_MS, ResponseConsumer
from nexus_channel_wechat.sender import SendResult
from nexus_channel_wechat.sticker_delivery import StickerDeliveryJournal

MD5 = "a" * 32


def make_journal() -> tuple[StickerDeliveryJournal, Mock, Mock]:
    redis = Mock()
    redis.lock.return_value.acquire.return_value = True
    redis.get.return_value = None
    redis.zrangebyscore.return_value = []
    return StickerDeliveryJournal(redis, tenant="t1", instance="wx-1", daily_limit=4), redis, Mock()


def test_confirmed_sticker_records_part_and_reply_in_one_transaction() -> None:
    journal, redis, sender = make_journal()
    sender.send_sticker.return_value = SendResult(ok=True, confirmed=True)
    result = journal.send(sender, part_key="r1#1", conversation="c1", md5=MD5)
    assert result.confirmed
    redis.pipeline.return_value.set.assert_called_once()
    assert redis.pipeline.return_value.set.call_args.args[1] == "confirmed"
    sticker_write = redis.pipeline.return_value.zadd.call_args_list[0]
    assert sticker_write.args[0] == journal.receipts_key
    assert json.loads(next(iter(sticker_write.args[1]))) == ["r1#1", "c1", MD5]
    redis.pipeline.return_value.execute.assert_called_once()


@pytest.mark.parametrize("status", ["in_flight", "unknown"])
def test_unknown_prior_attempt_does_not_click_again(status: str) -> None:
    journal, redis, sender = make_journal()
    redis.get.return_value = status
    result = journal.send(sender, part_key="r1#1", conversation="c1", md5=MD5)
    assert not result.ok and not result.retryable
    sender.send_sticker.assert_not_called()


def test_safe_pre_click_failure_releases_attempt_for_retry() -> None:
    journal, redis, sender = make_journal()
    sender.send_sticker.return_value = SendResult(ok=False, skipped=True)
    result = journal.send(sender, part_key="r1#1", conversation="c1", md5=MD5)
    assert result.skipped
    redis.delete.assert_called_once_with("nexus:sticker:part:t1:wx-1:r1#1")
    redis.pipeline.assert_not_called()


def test_global_limit_blocks_dispatch_even_for_a_new_conversation() -> None:
    journal, redis, sender = make_journal()
    redis.zrangebyscore.return_value = [
        (json.dumps([f"r{i}#0", f"c{i}", MD5]), 1000 + i) for i in range(4)
    ]
    result = journal.send(sender, part_key="new#1", conversation="new-chat", md5=MD5)
    assert result.declined and result.detail == "sticker_delivery_frequency"
    sender.send_sticker.assert_not_called()


def test_consumer_claims_pending_from_other_workers() -> None:
    _, redis, sender = make_journal()
    redis.xautoclaim.return_value = ["0-0", [("1-0", {"type": "response.ready"})], []]
    consumer = ResponseConsumer(redis, sender, consumer_name="new-pid", channel_instance_id="wx-1")
    assert consumer._read_abandoned() == [("1-0", {"type": "response.ready"})]
    redis.xautoclaim.assert_called_once_with(
        "nexus.events", "wechat", "new-pid", CLAIM_IDLE_MS, start_id="0-0", count=10
    )
