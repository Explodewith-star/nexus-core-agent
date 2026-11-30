"""出站消费者的行为测试（P3-R4）。

用真实 Redis：streams 的 group/pending/ack 语义用 fake 模拟容易骗自己，
而这个模块的价值全在那些语义上。Redis 不可用时整组跳过。

每个用例用独立的 stream 与 group 名，避免互相干扰。
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Callable, Generator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import redis
from redis import Redis

from nexus_channel_wechat.consumer import CLAIM_IDLE_MS, ConsumeStats, ResponseConsumer
from nexus_channel_wechat.response_preflight import SourcePreflightUnavailableError
from nexus_channel_wechat.sender import SendResult, UiaSender

REDIS_URL = os.environ.get("NEXUS_CHANNEL_TEST_REDIS_URL", "redis://127.0.0.1:6380/0")
INSTANCE = "wx-test"


class RecordingSender:
    """``ok`` / ``retryable`` / ``skipped`` 可运行时切换，用于模拟不同失败语义。"""

    def __init__(
        self,
        *,
        ok: bool = True,
        detail: str = "fake",
        retryable: bool = True,
        skipped: bool = False,
    ) -> None:
        self.calls: list[tuple[str, str]] = []
        self.mention_calls: list[tuple[str, str, tuple[str, ...]]] = []
        self.sticker_calls: list[tuple[str, str]] = []
        self.quote_calls: list[tuple[str, str, str]] = []
        self.quote_targets: list[str] = []
        self.quote_target_text = ""
        self.quote_ok = True
        self.quote_retryable = True
        self.declined = False
        self.ok = ok
        self.detail = detail
        self.retryable = retryable
        self.skipped = skipped

    def send_text(
        self,
        conversation_id: str,
        text: str,
        *,
        mention_channel_user_ids: tuple[str, ...] = (),
    ) -> SendResult:
        self.calls.append((conversation_id, text))
        self.mention_calls.append((conversation_id, text, tuple(mention_channel_user_ids)))
        if self.skipped:
            return SendResult(ok=False, detail="前台是全屏应用", skipped=True, retryable=True)
        return SendResult(ok=self.ok, detail=self.detail, dry_run=True, retryable=self.retryable)

    def send_sticker(self, conversation_id: str, md5: str) -> SendResult:
        self.sticker_calls.append((conversation_id, md5))
        if self.declined:
            return SendResult(ok=False, detail="panel_match_uncertain", declined=True)
        return SendResult(ok=self.ok, detail=self.detail, dry_run=True, retryable=self.retryable)

    def favorite_sticker(self, conversation_id: str, md5: str) -> SendResult:
        return SendResult(ok=False, detail="fixture", declined=True)

    def send_quote(self, conversation_id: str, text: str, target_text: str) -> SendResult:
        self.quote_calls.append((conversation_id, text, target_text))
        if self.skipped:
            return SendResult(ok=False, detail="前台是全屏应用", skipped=True, retryable=True)
        return SendResult(
            ok=self.quote_ok, detail="fake-quote", dry_run=True, retryable=self.quote_retryable
        )

    def quote_target(self, message_id: str) -> str:
        self.quote_targets.append(message_id)
        return self.quote_target_text


@pytest.fixture
def client() -> Generator[Redis, None, None]:
    c = Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        c.ping()
    except redis.RedisError:
        pytest.skip(f"需要可达的 Redis：{REDIS_URL}")
    try:
        yield c
    finally:
        c.close()


@pytest.fixture
def names(client: Redis) -> Generator[tuple[str, str], None, None]:
    tag = uuid.uuid4().hex[:8]
    stream, group = f"test:{tag}", f"grp:{tag}"
    # 幂等键是 instance+response_id，跨用例/跨运行会残留，先清掉
    for key in client.scan_iter(f"nexus:sent:{INSTANCE}:*"):
        client.delete(key)
    # 会话速率计数同样跨用例累积（都用 chat-1），不清会让后面的用例全被限流
    for key in client.scan_iter(f"nexus:rate:{INSTANCE}:*"):
        client.delete(key)
    yield stream, group
    client.delete(stream)
    for key in client.scan_iter(f"nexus:rate:{INSTANCE}:*"):
        client.delete(key)


def payload(
    *,
    response_id: str | None = None,
    instance: str = INSTANCE,
    text: str = "先看 df -h 确认分区",
    action: str = "reply",
    expires_at: str | None = None,
    conversation_id: str = "chat-1",
    source_fence_required: bool = False,
    quote: bool = False,
    quote_text: str = "",
) -> dict[str, Any]:
    # response_id 默认随机：幂等键是 instance+response_id，固定值会让用例互相干扰
    resolved_id = response_id or f"resp-{uuid.uuid4().hex[:8]}"
    body: dict[str, Any] = {
        "schema_version": "1.0",
        "response_id": resolved_id,
        "idempotency_key": f"resp:{conversation_id}:{resolved_id}",
        "created_at": "2026-10-30T12:00:00Z",
        "scope": {"tenant_id": "t1"},
        "channel": {"channel_type": "wechat_desktop", "channel_instance_id": instance},
        "conversation_id": conversation_id,
        "action": action,
    }
    if action == "reply":
        body["reply_to"] = {"message_id": "source-1", "quote": quote}
        if quote_text:
            body["ext"] = {"quote_target_text": quote_text}
        if source_fence_required:
            body.setdefault("ext", {})["memory_source_fence_required"] = True
        body["content_parts"] = [{"type": "text", "text": text}]
        body["delivery"] = {
            "mode": "immediate",
            "expires_at": expires_at,
            "defer_reason": None,
            "max_attempts": 1,
            "send_after": None,
        }
        body["disclosure"] = {"scope": "current_conversation", "decision": "allow", "reasons": []}
    return body


def push(
    client: Redis, stream: str, body: dict[str, Any], *, event_type: str = "response.ready"
) -> str:
    return str(
        client.xadd(stream, {"type": event_type, "payload": json.dumps(body, ensure_ascii=False)})
    )


def consumer(
    client: Redis,
    sender: RecordingSender,
    names: tuple[str, str],
    *,
    defer_retry_seconds: float = 15.0,
    defer_max_seconds: float = 300.0,
    source_preflight: Callable[[dict[str, Any]], bool] | None = None,
) -> ResponseConsumer:
    stream, group = names
    c = ResponseConsumer(
        client,
        sender,
        stream=stream,
        group=group,
        consumer_name="c1",
        channel_instance_id=INSTANCE,
        block_ms=10,
        defer_retry_seconds=defer_retry_seconds,
        defer_max_seconds=defer_max_seconds,
        source_preflight=source_preflight,
    )
    c.ensure_group()
    return c


# ------------------------------------------------------------------ 正常路径


def test_reply_is_sent_and_acked(client, names) -> None:  # type: ignore[no-untyped-def]
    sender = RecordingSender()
    push(client, names[0], payload())

    stats = consumer(client, sender, names).run_once()

    assert stats.sent == 1
    assert sender.calls == [("chat-1", "先看 df -h 确认分区")]
    # ACK 掉之后 pending 应为空
    pending = client.xpending(names[0], names[1])
    assert pending["pending"] == 0


# ------------------------------------------------------------------ 引用回复


def test_quote_reply_is_used_when_the_target_resolves(client, names) -> None:  # type: ignore[no-untyped-def]
    """平台要求引用、且通道能按 message_id 取回原文时，走引用发送。"""
    sender = RecordingSender()
    sender.quote_target_text = "说的是哪一条"
    push(client, names[0], payload(quote=True))

    consumer(client, sender, names).run_once()

    assert sender.quote_targets == ["source-1"]
    assert sender.quote_calls == [("chat-1", "先看 df -h 确认分区", "说的是哪一条")]
    assert sender.calls == []


def test_quote_reply_prefers_the_text_sent_by_the_platform(client, names) -> None:  # type: ignore[no-untyped-def]
    """平台下发的原文优先：不去库里按 local_id 反查（跨分片会撞同号）。"""
    sender = RecordingSender()
    push(client, names[0], payload(quote=True, quote_text="wxid_abc123:\n说的是哪一条"))

    consumer(client, sender, names).run_once()

    assert sender.quote_targets == []
    assert sender.quote_calls == [("chat-1", "先看 df -h 确认分区", "说的是哪一条")]


def test_quote_falls_back_to_plain_text_when_the_target_is_missing(client, names) -> None:  # type: ignore[no-untyped-def]
    """取不回原文（图片/已滚走/查库失败）就普通发——**绝不丢回复**。"""
    sender = RecordingSender()
    push(client, names[0], payload(quote=True))

    stats = consumer(client, sender, names).run_once()

    assert sender.quote_calls == []
    assert sender.calls == [("chat-1", "先看 df -h 确认分区")]
    assert stats.sent == 1


def test_failed_quote_falls_back_to_plain_send(client, names) -> None:  # type: ignore[no-untyped-def]
    """引用失败且**确定没发出去**时，退回普通发送。"""
    sender = RecordingSender()
    sender.quote_target_text = "说的是哪一条"
    sender.quote_ok = False
    sender.quote_retryable = True
    push(client, names[0], payload(quote=True))

    consumer(client, sender, names).run_once()

    assert len(sender.quote_calls) == 1
    assert sender.calls == [("chat-1", "先看 df -h 确认分区")]


def test_uncertain_quote_result_is_never_resent(client, names) -> None:  # type: ignore[no-untyped-def]
    """「已操作发送但未确认」时不能再发一遍——那会变成两条。"""
    sender = RecordingSender()
    sender.quote_target_text = "说的是哪一条"
    sender.quote_ok = False
    sender.quote_retryable = False
    push(client, names[0], payload(quote=True))

    consumer(client, sender, names).run_once()

    assert len(sender.quote_calls) == 1
    assert sender.calls == []


def test_fenced_reply_requires_successful_source_preflight(client, names) -> None:  # type: ignore[no-untyped-def]
    sender = RecordingSender()
    checked: list[str] = []

    def preflight(body: dict[str, Any]) -> bool:
        checked.append(str(body["reply_to"]["message_id"]))
        return True

    push(client, names[0], payload(source_fence_required=True))
    stats = consumer(client, sender, names, source_preflight=preflight).run_once()

    assert stats.sent == 1
    assert checked == ["source-1"]
    assert sender.calls == [("chat-1", "先看 df -h 确认分区")]


def test_invalidated_source_is_skipped_before_send(client, names) -> None:  # type: ignore[no-untyped-def]
    sender = RecordingSender()
    push(client, names[0], payload(source_fence_required=True))

    stats = consumer(client, sender, names, source_preflight=lambda _body: False).run_once()

    assert stats.sent == 0 and stats.skipped == 1
    assert sender.calls == []
    assert client.xpending(names[0], names[1])["pending"] == 0


def test_source_preflight_runs_before_each_text_part(client, names) -> None:  # type: ignore[no-untyped-def]
    sender = RecordingSender()
    checks = iter((True, False))
    body = payload(source_fence_required=True)
    body["content_parts"] = [
        {"type": "text", "text": "第一段"},
        {"type": "text", "text": "第二段"},
    ]
    push(client, names[0], body)

    stats = consumer(
        client,
        sender,
        names,
        source_preflight=lambda _body: next(checks),
    ).run_once()

    assert stats.sent == 0 and stats.skipped == 1
    assert sender.calls == [("chat-1", "第一段")]
    assert client.xpending(names[0], names[1])["pending"] == 0


def test_missing_source_preflight_fails_closed(client, names) -> None:  # type: ignore[no-untyped-def]
    sender = RecordingSender()
    push(client, names[0], payload(source_fence_required=True))

    stats = consumer(client, sender, names).run_once()

    assert stats.sent == 0 and stats.skipped == 1
    assert sender.calls == []
    assert client.xpending(names[0], names[1])["pending"] == 0


def test_unavailable_source_preflight_defers_without_sending(client, names) -> None:  # type: ignore[no-untyped-def]
    sender = RecordingSender()

    def unavailable(_body: dict[str, Any]) -> bool:
        raise SourcePreflightUnavailableError("http_503")

    push(client, names[0], payload(source_fence_required=True))
    stats = consumer(
        client,
        sender,
        names,
        source_preflight=unavailable,
        defer_retry_seconds=0.01,
    ).run_once()

    assert stats.sent == 0 and stats.deferred == 1
    assert sender.calls == []
    assert client.xpending(names[0], names[1])["pending"] == 1


def test_multiple_text_parts_are_sent_one_by_one(client, names) -> None:  # type: ignore[no-untyped-def]
    """多个 text part = 多条独立消息（W3 分条），不是拼成一条。

    以前是 ``"\\n".join(...)``，于是"分条"在通道侧被悄悄合并回一大段——
    模型分得再好也白分。
    """
    sender = RecordingSender()
    body = payload()
    body["content_parts"] = [
        {"type": "text", "text": "第一行"},
        {"type": "text", "text": "第二行"},
    ]
    push(client, names[0], body)

    consumer(client, sender, names).run_once()

    assert sender.calls == [("chat-1", "第一行"), ("chat-1", "第二行")]


def test_replay_does_not_resend_already_sent_parts(client, names) -> None:  # type: ignore[no-untyped-def]
    """模拟"第一段发完、进程崩了"，重投时第一段不能再发一遍。

    幂等键按段记（``response_id#0`` / ``#1``）就是为了这个：整条级别的幂等
    在"发了一半"的场景下帮不上忙。
    """
    sender = RecordingSender()
    body = payload()
    body["content_parts"] = [
        {"type": "text", "text": "甲"},
        {"type": "text", "text": "乙"},
    ]
    push(client, names[0], body)
    first = consumer(client, sender, names)
    first.run_once()
    assert len(sender.calls) == 2

    # 清掉整条级别的标记，模拟"没来得及写整条标记就崩了"
    client.delete(*[k for k in client.scan_iter("nexus:sent:*")])
    client.set(f"nexus:sent:{INSTANCE}:{body['response_id']}#0", "1")

    second = consumer(client, sender, names)
    push(client, names[0], body)
    second.run_once()

    assert sender.calls == [("chat-1", "甲"), ("chat-1", "乙"), ("chat-1", "乙")]


# ------------------------------------------------------------------ 路由与过滤


def test_other_instance_is_ignored(client, names) -> None:  # type: ignore[no-untyped-def]
    sender = RecordingSender()
    push(client, names[0], payload(instance="wx-other"))

    stats = consumer(client, sender, names).run_once()

    assert stats.sent == 0
    assert sender.calls == []
    assert client.xpending(names[0], names[1])["pending"] == 0, "不是给我的也该 ACK，否则堵塞别人"


def test_non_reply_action_is_skipped(client, names) -> None:  # type: ignore[no-untyped-def]
    sender = RecordingSender()
    push(client, names[0], payload(action="no_reply"))

    stats = consumer(client, sender, names).run_once()

    assert stats.sent == 0
    assert sender.calls == []


def test_other_event_type_is_skipped(client, names) -> None:  # type: ignore[no-untyped-def]
    sender = RecordingSender()
    push(client, names[0], payload(), event_type="message.received")

    stats = consumer(client, sender, names).run_once()

    assert stats.sent == 0
    assert sender.calls == []


# ------------------------------------------------------------------ 幂等与毒丸


def test_same_response_id_is_sent_once(client, names) -> None:  # type: ignore[no-untyped-def]
    sender = RecordingSender()
    consumer_ = consumer(client, sender, names)

    push(client, names[0], payload(response_id="dup-1"))
    consumer_.run_once()
    push(client, names[0], payload(response_id="dup-1"))
    consumer_.run_once()

    assert len(sender.calls) == 1, "同一 response_id 不能发两次"


@pytest.mark.parametrize("legacy", [False, True])
def test_crash_after_text_submission_is_not_sent_again(
    client: Redis, names: tuple[str, str], legacy: bool
) -> None:
    class InterruptedSender(RecordingSender):
        def send_text(
            self,
            conversation_id: str,
            text: str,
            *,
            mention_channel_user_ids: tuple[str, ...] = (),
        ) -> SendResult:
            super().send_text(
                conversation_id, text, mention_channel_user_ids=mention_channel_user_ids
            )
            raise SystemExit("process exited before recording delivery")

    stream, group = names
    original = InterruptedSender()
    started = consumer(client, original, names)
    body = payload()
    if legacy:
        body.pop("response_id")
        body.pop("idempotency_key")
    entry = push(client, stream, body)
    with pytest.raises(SystemExit):
        started.run_once()
    assert len(original.calls) == 1
    assert client.xpending(stream, group)["pending"] == 1
    client.xclaim(stream, group, "c1", min_idle_time=0, message_ids=[entry], idle=CLAIM_IDLE_MS + 1)

    after_restart = RecordingSender()
    restarted = ResponseConsumer(
        client,
        after_restart,
        stream=stream,
        group=group,
        consumer_name="new-pid",
        channel_instance_id=INSTANCE,
        block_ms=10,
    )
    stats = restarted.run_once()

    assert stats.unknown == 1
    assert after_restart.calls == []
    assert client.xpending(stream, group)["pending"] == 0


def test_redis_write_failure_keeps_response_pending_without_submission(
    client: Redis, names: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(*args: object, **kwargs: object) -> None:
        raise redis.ConnectionError("fixture Redis unavailable")

    sender = RecordingSender()
    worker = consumer(client, sender, names)
    push(client, names[0], payload())

    with monkeypatch.context() as patch:
        patch.setattr(client, "set", unavailable)
        assert worker.run_once().deferred == 1
        assert sender.calls == []
        assert client.xpending(names[0], names[1])["pending"] == 1

    assert worker.run_once().sent == 1
    assert len(sender.calls) == 1
    assert client.xpending(names[0], names[1])["pending"] == 0


def test_worker_recovers_when_redis_is_unavailable_at_startup(
    client: Redis, names: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sender = RecordingSender()
    worker = consumer(client, sender, names)
    push(client, names[0], payload())
    stop = threading.Event()
    ensure_group = worker.ensure_group
    run_once = worker.run_once
    attempts = 0

    def reconnect() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise redis.ConnectionError("fixture Redis unavailable at startup")
        ensure_group()

    def consume_once() -> ConsumeStats:
        try:
            return run_once()
        finally:
            stop.set()

    monkeypatch.setattr(worker, "ensure_group", reconnect)
    monkeypatch.setattr(worker, "run_once", consume_once)
    worker.run_forever(stop, idle_wait_seconds=0)

    assert attempts == 2
    assert len(sender.calls) == 1
    assert client.xpending(names[0], names[1])["pending"] == 0


def test_malformed_payload_is_acked_not_stuck(client, names) -> None:  # type: ignore[no-untyped-def]
    sender = RecordingSender()
    consumer_ = consumer(client, sender, names)
    client.xadd(names[0], {"type": "response.ready", "payload": "{not json"})

    stats = consumer_.run_once()

    assert stats.sent == 0
    assert client.xpending(names[0], names[1])["pending"] == 0, "毒丸消息必须 ACK，否则永久堵塞"

    # 后续正常消息仍能处理
    push(client, names[0], payload(response_id="after-poison"))
    assert consumer_.run_once().sent == 1


def test_expired_response_is_not_sent(client, names) -> None:  # type: ignore[no-untyped-def]
    sender = RecordingSender()
    past = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    push(client, names[0], payload(expires_at=past))

    stats = consumer(client, sender, names).run_once()

    assert stats.sent == 0
    assert sender.calls == []


# ------------------------------------------------------------------ 失败路径


def test_send_failure_is_not_acked(client, names) -> None:  # type: ignore[no-untyped-def]
    """确定没发出去时留在 PEL，否则消息就丢了。"""
    sender = RecordingSender(ok=False, detail="uia not ready", retryable=True)
    consumer_ = consumer(client, sender, names)
    push(client, names[0], payload())

    stats = consumer_.run_once()

    assert stats.failed == 1
    assert sender.calls == [("chat-1", "先看 df -h 确认分区")]
    assert client.xpending(names[0], names[1])["pending"] == 1, "失败的消息要留下重试"


def test_ambiguous_send_is_acked_to_prevent_duplicates(client, names) -> None:  # type: ignore[no-untyped-def]
    """**最危险的一条**：已操作发送但结果不明时，必须 ACK 掉。

    UIA 已经点过发送、只是数据库没确认，消息可能已经到对方那里了。
    这时如果按普通失败去重试，用户会收到两条一样的消息。
    宁可少发一次（可人工补），也不要发两遍。
    """
    sender = RecordingSender(ok=False, detail="已操作发送，数据库未确认", retryable=False)
    consumer_ = consumer(client, sender, names)
    push(client, names[0], payload())

    stats = consumer_.run_once()

    assert stats.failed == 1
    assert len(sender.calls) == 1, "不该重试"
    assert client.xpending(names[0], names[1])["pending"] == 0, "必须 ACK，否则下轮会重发"
    # 但只要再跑一轮也不该重发
    consumer_.run_once()
    assert len(sender.calls) == 1


def test_pre_send_failure_waits_before_retry_and_is_not_acked(client, names, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    clock = [1000.0]
    monkeypatch.setattr("nexus_channel_wechat.consumer.time.monotonic", lambda: clock[0])
    ok, detail, retryable = UiaSender._judge(
        {
            "status": "失败",
            "message": "安全发送已中止：发送前数据库水位不可用，未操作发送",
            "data": {"send_attempted": False},
        }
    )
    sender = RecordingSender(ok=ok, detail=detail, retryable=retryable)
    consumer_ = consumer(client, sender, names)
    push(client, names[0], payload())

    consumer_.run_once()
    assert len(sender.calls) == 1
    assert client.xpending(names[0], names[1])["pending"] == 1

    sender.ok = True
    assert consumer_.run_once().deferred == 1
    assert len(sender.calls) == 1
    clock[0] += 15.0
    stats = consumer_.run_once()

    assert stats.sent == 1
    assert len(sender.calls) == 2, "重试必须重新调用发送"
    assert client.xpending(names[0], names[1])["pending"] == 0


def test_safe_failure_deferral_expires_with_actual_reason_in_warning(
    client: Redis,
    names: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr("nexus_channel_wechat.consumer.time.monotonic", lambda: clock[0])
    reason = "发送前数据库水位不可用，未操作发送"
    sender = RecordingSender(ok=False, detail=reason, retryable=True)
    consumer_ = consumer(client, sender, names, defer_max_seconds=30.0)
    push(client, names[0], payload())
    consumer_.run_once()
    clock[0] += 30.0
    assert consumer_.run_once().skipped == 1
    assert len(sender.calls) == 1
    assert client.xpending(names[0], names[1])["pending"] == 0
    assert any(
        record.levelname == "WARNING" and reason in record.message for record in caplog.records
    )


def test_partial_reply_safe_failure_retries_only_unsent_part(client, names, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    clock = [1000.0]
    monkeypatch.setattr("nexus_channel_wechat.consumer.time.monotonic", lambda: clock[0])

    class FailSecondOnce(RecordingSender):
        def send_text(
            self,
            conversation_id: str,
            text: str,
            *,
            mention_channel_user_ids: tuple[str, ...] = (),
        ) -> SendResult:
            self.calls.append((conversation_id, text))
            return SendResult(
                ok=len(self.calls) != 2, detail="确定未发", retryable=True, dry_run=True
            )

    sender = FailSecondOnce()
    consumer_ = consumer(client, sender, names)
    body = payload()
    body["content_parts"] = [
        {"type": "text", "text": "第一段"},
        {"type": "text", "text": "第二段"},
    ]
    push(client, names[0], body)
    assert consumer_.run_once().failed == 1
    assert consumer_.run_once().deferred == 1
    clock[0] += 15.0
    assert consumer_.run_once().sent == 1
    assert [text for _, text in sender.calls] == ["第一段", "第二段", "第二段"]


# ------------------------------------------------------ 全屏保护（跳过≠丢弃）


def test_fullscreen_skip_is_not_acked_and_sent_on_retry(client, names) -> None:  # type: ignore[no-untyped-def]
    """全屏保护生效时**不能 ACK**：那只是"现在不方便"，不是"这条没用了"。

    回归用：这条路径原来在 skip 之后走到 ``sent_parts == 0`` 分支直接 ACK，
    于是用户开着游戏问的话永远得不到回复，日志里只有一行 INFO——
    模型调用白花、回复凭空消失，而且很难和"模型没生成"区分开。
    """
    sender = RecordingSender(skipped=True)
    consumer_ = consumer(client, sender, names, defer_retry_seconds=0.0)
    push(client, names[0], payload())

    stats = consumer_.run_once()

    assert stats.deferred == 1
    assert stats.sent == 0
    assert client.xpending(names[0], names[1])["pending"] == 1, "跳过绝不能被 ACK"

    sender.skipped = False
    stats = consumer_.run_once()

    assert stats.sent == 1
    assert sender.calls == [("chat-1", "先看 df -h 确认分区")] * 2
    assert client.xpending(names[0], names[1])["pending"] == 0, "发出后才 ACK"


def test_skip_retry_waits_between_attempts(client, names) -> None:  # type: ignore[no-untyped-def]
    """重试间隔内的几轮不该反复去撞发送器，否则日志会被刷满。"""
    sender = RecordingSender(skipped=True)
    consumer_ = consumer(client, sender, names, defer_retry_seconds=60.0)
    push(client, names[0], payload())

    consumer_.run_once()
    assert len(sender.calls) == 1

    stats = consumer_.run_once()

    assert stats.deferred == 1
    assert len(sender.calls) == 1, "还没到重试时间就不该再调用发送"
    assert client.xpending(names[0], names[1])["pending"] == 1


def test_skip_is_given_up_after_deadline_with_warning(
    client: Redis,
    names: tuple[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """一直不方便发不能无限攒着：到点放弃，而且必须是 WARNING。

    放弃本身可以接受（一条十分钟后才发出的聊天回复已经没意义），
    但静默放弃不可接受——这正是原来那条路径的毛病。
    """
    import logging

    sender = RecordingSender(skipped=True)
    consumer_ = consumer(client, sender, names, defer_retry_seconds=0.0, defer_max_seconds=0.0)
    push(client, names[0], payload())

    with caplog.at_level(logging.WARNING):
        consumer_.run_once()
        stats = consumer_.run_once()

    assert stats.skipped == 1
    assert client.xpending(names[0], names[1])["pending"] == 0, "放弃时必须 ACK"
    assert any("放弃这条已生成的回复" in record.message for record in caplog.records)


def test_skip_after_partially_sent_resends_only_missing_parts(client, names) -> None:  # type: ignore[no-untyped-def]
    """多段里第一段已发、第二段被跳过：重试只能补第二段。"""
    sender = RecordingSender()
    body = payload()
    body["content_parts"] = [
        {"type": "text", "text": "第一行"},
        {"type": "text", "text": "第二行"},
    ]
    push(client, names[0], body)

    calls = {"n": 0}
    real_send = sender.send_text

    def flaky(
        conversation_id: str,
        text: str,
        *,
        mention_channel_user_ids: tuple[str, ...] = (),
    ) -> SendResult:
        calls["n"] += 1
        if calls["n"] == 2:  # 第二段遇到全屏
            sender.calls.append((conversation_id, text))
            return SendResult(ok=False, detail="全屏", skipped=True, retryable=True)
        return real_send(conversation_id, text, mention_channel_user_ids=mention_channel_user_ids)

    sender.send_text = flaky  # type: ignore[method-assign]
    consumer_ = consumer(client, sender, names, defer_retry_seconds=0.0)

    consumer_.run_once()
    stats = consumer_.run_once()

    assert stats.sent == 1
    assert sender.calls == [
        ("chat-1", "第一行"),
        ("chat-1", "第二行"),  # 被跳过的那次
        ("chat-1", "第二行"),  # 重试只补第二段
    ]
    assert client.xpending(names[0], names[1])["pending"] == 0


# ------------------------------------------------------------------- 熔断


def test_breaker_stops_sending_after_repeated_failures(client, names) -> None:  # type: ignore[no-untyped-def]
    """连续失败后熔断：不再调用发送，且**不 ACK**（消息留待冷却后补发）。

    ACK 掉等于"这条永远不发了"，而熔断是临时状态。这是本用例最容易写错的
    地方——"跳过"和"放弃"必须分开。
    """
    from nexus_channel_wechat.breaker import CircuitBreaker

    sender = RecordingSender(ok=False, retryable=True)
    consumer_ = ResponseConsumer(
        client,
        sender,
        stream=names[0],
        group=names[1],
        consumer_name="c1",
        channel_instance_id=INSTANCE,
        block_ms=10,
        breaker=CircuitBreaker(failure_threshold=2, cooldown_seconds=1800),
    )
    consumer_.ensure_group()

    for _ in range(3):
        push(client, names[0], payload())
        consumer_.run_once()

    # 前两条真的试过，第三条被熔断挡在门外
    assert len(sender.calls) == 2
    assert client.xpending(names[0], names[1])["pending"] == 0, "熔断期间也要 ACK，避免恢复时刷积压"


def test_rate_guard_caps_actual_sends_not_decisions(client, names) -> None:  # type: ignore[no-untyped-def]
    """分条是一扇绕过平台配额的后门：一次决策可能真的发出 3 条。

    平台的配额按 chat_actions 计数（一次决策一行），所以最后一道闸必须建在
    真正发送的一侧、按**实际条数**数。
    """
    from nexus_channel_wechat.rate_guard import (
        ConversationRateGuard,
        RateGuardConfig,
        RateLimit,
    )

    sender = RecordingSender()
    c = ResponseConsumer(
        client,
        sender,
        stream=names[0],
        group=names[1],
        consumer_name="c1",
        channel_instance_id=INSTANCE,
        block_ms=10,
        rate_guard=ConversationRateGuard(
            client,
            instance=INSTANCE,
            config=RateGuardConfig(
                direct=RateLimit(per_minute=2, per_hour=10),
                group=RateLimit(per_minute=2, per_hour=10),
            ),
        ),
    )
    c.ensure_group()
    body = payload()
    body["content_parts"] = [{"type": "text", "text": t} for t in ("甲", "乙", "丙", "丁")]
    push(client, names[0], body)

    c.run_once()

    assert [call[1] for call in sender.calls] == ["甲", "乙"], "每分钟 2 条，第 3 段必须拦下"


# ------------------------------------------------------------------ 表情分段

STICKER_MD5 = "66047f74cb583db50429ab876947eeaf"


def sticker_payload(**kwargs: Any) -> dict[str, Any]:
    body = payload(**kwargs)
    body["content_parts"] = [
        *body["content_parts"],
        {"type": "image", "media_ref": f"sticker:{STICKER_MD5}"},
    ]
    return body


def test_sticker_part_is_sent_after_the_text(client, names) -> None:  # type: ignore[no-untyped-def]
    """一条"文字 + 表情"的回复：文字先发，表情后发，都算真实条数。"""
    sender = RecordingSender()
    push(client, names[0], sticker_payload())

    stats = consumer(client, sender, names).run_once()

    assert stats.sent == 1
    assert sender.calls == [("chat-1", "先看 df -h 确认分区")]
    assert sender.sticker_calls == [("chat-1", STICKER_MD5)]


def test_declined_sticker_is_acked_not_retried(client, names) -> None:  # type: ignore[no-untyped-def]
    """认不准 → 主动不发：不重试、不进熔断，文字照常发出去。"""
    sender = RecordingSender()
    sender.declined = True
    push(client, names[0], sticker_payload())

    stats = consumer(client, sender, names).run_once()

    assert stats.sent == 0
    assert stats.partial == 1
    assert sender.calls == [("chat-1", "先看 df -h 确认分区")]
    assert client.xpending(names[0], names[1])["pending"] == 0


def test_only_sticker_reply_is_still_sent(client, names) -> None:  # type: ignore[no-untyped-def]
    sender = RecordingSender()
    body = sticker_payload()
    body["content_parts"] = [{"type": "image", "media_ref": f"sticker:{STICKER_MD5}"}]
    push(client, names[0], body)

    stats = consumer(client, sender, names).run_once()

    assert stats.sent == 1
    assert sender.calls == []
    assert sender.sticker_calls == [("chat-1", STICKER_MD5)]


def test_restart_claims_pending_sticker_without_resending_text(
    client: Redis, names: tuple[str, str]
) -> None:
    stream, group = names
    sender = RecordingSender()
    restarted = consumer(client, sender, names)
    body = sticker_payload()
    entry = push(client, stream, body)
    client.xreadgroup(group, "old-pid", {stream: ">"}, count=1)
    client.xclaim(
        stream, group, "old-pid", min_idle_time=0, message_ids=[entry], idle=CLAIM_IDLE_MS + 1
    )
    client.set(f"nexus:sent:{INSTANCE}:{body['response_id']}#0", "1")

    stats = restarted.run_once()

    assert stats.sent == 1
    assert sender.calls == []
    assert sender.sticker_calls == [("chat-1", STICKER_MD5)]
    assert client.xpending(stream, group)["pending"] == 0


def test_malformed_sticker_ref_is_ignored(client, names) -> None:  # type: ignore[no-untyped-def]
    """media_ref 不像 md5 就当成没有表情，绝不能拿着脏值去点面板。"""
    sender = RecordingSender()
    body = payload()
    body["content_parts"] = [
        {"type": "text", "text": "嗯"},
        {"type": "image", "media_ref": "sticker:../../etc"},
        {"type": "image", "media_ref": "image:abc"},
    ]
    push(client, names[0], body)

    consumer(client, sender, names).run_once()

    assert sender.calls == [("chat-1", "嗯")]
    assert sender.sticker_calls == []
