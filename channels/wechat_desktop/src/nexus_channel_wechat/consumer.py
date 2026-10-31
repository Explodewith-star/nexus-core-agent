"""出站消费：从 Redis Stream 读 ``response.ready`` 并发送。

这是 P3-R4 的实现。此前通道只有入站（采集 → 映射 → 投递到平台），
平台生成的回复写进 Redis 后没有任何人取——整条链路缺最后一环。

三条必须守住的规则：

1. **只处理属于自己的响应**。同一 stream 上所有适配器实例都在订阅，
   靠 ``payload.channel.channel_instance_id`` 路由；匹配不上就 ACK 掉，
   让别的实例去处理。没有这个字段就没法做多实例（P3-R4 前补的契约缺口）。
2. **发送成功才标记幂等键**。同一 ``response_id`` 绝不发两次——重复给
   用户发消息比暂时不发更糟。标记放在发送之后，是因为发送成功后 Redis
   写入失败的窗口极小，而"发送失败却不重试"会真的丢消息。
3. **毒丸消息必须 ACK 掉**。无法解析的 payload 留在 pending 会让整个
   consumer 永久卡在同一条上，宁可丢一条错数据也不要堵住链路。

发送失败**不 ACK**：消息留在 PEL，下次 ``run_once`` 会先重读再处理。
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

import redis
from redis import Redis

from nexus_channel_wechat.breaker import CircuitBreaker
from nexus_channel_wechat.sender import OutboundSender

LOGGER = logging.getLogger("nexus.channel.wechat.consumer")

DEFAULT_STREAM = "nexus.events"
DEFAULT_GROUP = "wechat"
DEFAULT_SENT_TTL_SECONDS = 24 * 3600
RESPONSE_EVENT = "response.ready"


@dataclass(frozen=True, kw_only=True)
class ConsumeStats:
    read: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0

    def merge(self, other: ConsumeStats) -> ConsumeStats:
        return ConsumeStats(
            read=self.read + other.read,
            sent=self.sent + other.sent,
            skipped=self.skipped + other.skipped,
            failed=self.failed + other.failed,
        )


class ResponseConsumer:
    def __init__(
        self,
        redis_client: Redis,
        sender: OutboundSender,
        *,
        stream: str = DEFAULT_STREAM,
        group: str = DEFAULT_GROUP,
        consumer_name: str,
        channel_instance_id: str,
        batch: int = 10,
        block_ms: int = 1000,
        sent_ttl_seconds: int = DEFAULT_SENT_TTL_SECONDS,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self._redis = redis_client
        self._sender = sender
        self._stream = stream
        self._group = group
        self._consumer = consumer_name
        self._instance = channel_instance_id
        self._batch = batch
        self._block_ms = block_ms
        self._sent_ttl = sent_ttl_seconds
        self._breaker = breaker or CircuitBreaker()
        self.consumed = ConsumeStats()

    # ------------------------------------------------------------------ 组管理
    def ensure_group(self) -> None:
        """幂等创建 consumer group。

        起始位置用 ``0`` 而非 ``$``：通道比平台晚启动时，已经产生的响应
        应该补发而不是静默丢弃。代价是首次启动可能重放历史，靠幂等键兜住。
        """
        try:
            self._redis.xgroup_create(self._stream, self._group, id="0", mkstream=True)
            LOGGER.info("已创建 consumer group：%s/%s", self._stream, self._group)
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    # ------------------------------------------------------------------ 主循环
    def run_once(self) -> ConsumeStats:
        """先补处理上次失败/崩溃遗留的 pending，再读新消息。"""
        stats = ConsumeStats()
        for entry_id, fields in self._read("0"):
            stats = stats.merge(self._process(entry_id, fields))
        for entry_id, fields in self._read(">"):
            stats = stats.merge(self._process(entry_id, fields))
        self.consumed = self.consumed.merge(stats)
        return stats

    def run_forever(
        self,
        stop: threading.Event | None = None,
        *,
        idle_wait_seconds: float = 0.5,
    ) -> None:
        stopper = stop or threading.Event()
        LOGGER.info(
            "出站消费启动：stream=%s group=%s instance=%s",
            self._stream,
            self._group,
            self._instance,
        )
        try:
            self.ensure_group()
            while not stopper.is_set():
                stats = self.run_once()
                if stats.read == 0:
                    stopper.wait(idle_wait_seconds)
        except KeyboardInterrupt:
            LOGGER.info("收到中断，退出消费")
        finally:
            LOGGER.info("出站消费停止：%s", self.consumed)

    # ------------------------------------------------------------------ 内部
    def _read(self, entry_id: str) -> list[tuple[str, dict[str, Any]]]:
        try:
            batches = self._redis.xreadgroup(
                self._group,
                self._consumer,
                {self._stream: entry_id},
                count=self._batch,
                block=self._block_ms,
            )
        except redis.ResponseError as exc:
            if "NOGROUP" in str(exc):
                self.ensure_group()
                return []
            raise
        except redis.RedisError as exc:
            LOGGER.error("读取 stream 失败：%s", exc)
            return []

        if not batches:
            return []
        # redis-py 的返回类型标注过宽（可能是 str），这里收敛成实际结构
        typed = cast("list[tuple[str, list[tuple[str, dict[str, Any]]]]]", batches)
        entries: list[tuple[str, dict[str, Any]]] = []
        for _stream, items in typed:
            entries.extend((str(item_id), dict(fields)) for item_id, fields in items)
        return entries

    def _process(self, entry_id: str, fields: dict[str, Any]) -> ConsumeStats:
        if fields.get("type") != RESPONSE_EVENT:
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)

        payload = self._parse(fields.get("payload"))
        if payload is None:
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)

        if self._not_mine(payload):
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)

        if payload.get("action") != "reply":
            LOGGER.debug("非回复动作，跳过：action=%s", payload.get("action"))
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)

        conversation_id = payload.get("conversation_id")
        text = _extract_text(payload)
        if not conversation_id or not text:
            LOGGER.warning("响应缺少会话或正文，跳过：entry=%s", entry_id)
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)

        if _is_expired(payload):
            LOGGER.info("响应已过期，跳过：conversation=%s", conversation_id)
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)

        response_id = str(payload.get("response_id") or payload.get("idempotency_key") or "")
        if response_id and self._was_sent(response_id):
            LOGGER.debug("已发送过，跳过：%s", response_id)
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)

        if not self._breaker.allow():
            # ????**ACK ????**?????"???????"?
            #
            # ??????"??"???????????????????
            # ???????????"??????????"??????
            # ????????? 30 ???????????????????
            # ??????????????????????????
            LOGGER.error(
                "???????????????conversation=%s entry=%s",
                conversation_id,
                entry_id,
            )
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)

        previous = self._breaker.state
        result = self._sender.send_text(str(conversation_id), text)
        if result.skipped:
            # "????"????????????????????
            # ???????????????????
            pass
        elif result.ok:
            self._breaker.record_success()
        else:
            self._breaker.record_failure()
        if self._breaker.state is not previous:
            LOGGER.error(
                "????? %s -> %s????? %d ???? %ss?",
                previous,
                self._breaker.state,
                self._breaker.consecutive_failures,
                self._breaker.cooldown_seconds,
            )

        if not result.ok and not result.retryable:
            # 已操作发送但结果不明：ACK 掉，宁可少发一次也不发两遍。
            # 必须 ERROR 级别留痕，这是一条需要人工核对的消息。
            LOGGER.error(
                "发送结果不确定，已 ACK 防止重复（请人工确认是否送达）：conversation=%s detail=%s",
                conversation_id,
                result.detail,
            )
            self._ack(entry_id)
            return ConsumeStats(read=1, failed=1)

        if not result.ok:
            LOGGER.error(
                "发送失败（不 ACK，留待重试）：conversation=%s detail=%s",
                conversation_id,
                result.detail,
            )
            return ConsumeStats(read=1, failed=1)

        if response_id:
            self._remember_sent(response_id)
        self._ack(entry_id)
        LOGGER.info("已发送 -> %s（%d 字）", conversation_id, len(text))
        return ConsumeStats(read=1, sent=1)

    def _parse(self, raw: Any) -> dict[str, Any] | None:
        if raw is None:
            return None
        try:
            decoded = json.loads(raw if isinstance(raw, str | bytes) else str(raw))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            LOGGER.error("payload 无法解析，丢弃（毒丸消息不能堵塞链路）：%s", exc)
            return None
        return decoded if isinstance(decoded, dict) else None

    def _not_mine(self, payload: dict[str, Any]) -> bool:
        channel = payload.get("channel")
        if not isinstance(channel, dict):
            LOGGER.warning("响应缺少 channel 字段，无法路由，跳过")
            return True
        return channel.get("channel_instance_id") != self._instance

    def _was_sent(self, response_id: str) -> bool:
        try:
            return bool(self._redis.exists(self._sent_key(response_id)))
        except redis.RedisError as exc:
            LOGGER.warning("幂等检查失败，按未发送处理：%s", exc)
            return False

    def _remember_sent(self, response_id: str) -> None:
        try:
            self._redis.set(self._sent_key(response_id), "1", ex=self._sent_ttl)
        except redis.RedisError as exc:
            LOGGER.warning("幂等标记写入失败（可能重发一次）：%s", exc)

    def _sent_key(self, response_id: str) -> str:
        return f"nexus:sent:{self._instance}:{response_id}"

    def _ack(self, entry_id: str) -> None:
        try:
            self._redis.xack(self._stream, self._group, entry_id)
        except redis.RedisError as exc:
            LOGGER.warning("ACK 失败：%s", exc)


def _extract_text(payload: dict[str, Any]) -> str:
    """只拼接 text 类型的分段。媒体分段等到 P3-R2 接通再做。"""
    parts = payload.get("content_parts")
    if not isinstance(parts, list):
        return ""
    chunks = [
        str(part["text"])
        for part in parts
        if isinstance(part, dict) and part.get("type") == "text" and part.get("text")
    ]
    return "\n".join(chunks).strip()


def _is_expired(payload: dict[str, Any]) -> bool:
    delivery = payload.get("delivery")
    if not isinstance(delivery, dict):
        return False
    raw = delivery.get("expires_at")
    if not isinstance(raw, str) or not raw:
        return False
    try:
        deadline = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=UTC)
    return datetime.now(UTC) > deadline


def build_consumer(
    redis_url: str,
    sender: OutboundSender,
    *,
    consumer_name: str,
    channel_instance_id: str,
) -> ResponseConsumer:
    """便捷构造：默认连接本机 Redis。"""
    return ResponseConsumer(
        Redis.from_url(redis_url, decode_responses=True),
        sender,
        consumer_name=consumer_name,
        channel_instance_id=channel_instance_id,
    )


__all__ = ["DEFAULT_STREAM", "ConsumeStats", "ResponseConsumer", "build_consumer"]
