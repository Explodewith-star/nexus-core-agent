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
4. **全屏保护触发的"跳过"不 ACK**。那只是"现在不方便抢焦点"，不是"这条
   没用了"——离开 ACK 就等于把一条已经生成好、已经花过钱的回复静默删掉。
   这类条目不 ACK、按间隔重试，超过 ``defer_max_seconds`` 仍被挡才放弃，
   并且用 WARNING 留痕（INFO 级别的丢弃等于没有痕迹）。

发送失败**不 ACK**：消息留在 PEL，下次 ``run_once`` 会先重读再处理。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, cast

import redis
from redis import Redis

from nexus_channel_wechat.breaker import CircuitBreaker
from nexus_channel_wechat.rate_guard import ConversationRateGuard
from nexus_channel_wechat.response_preflight import (
    SourcePreflightRejectedError,
    SourcePreflightUnavailableError,
)
from nexus_channel_wechat.sender import OutboundSender, SendResult, visible_text
from nexus_channel_wechat.sticker_delivery import StickerDeliveryJournal
from nexus_channel_wechat.submission_guard import submission_guard

LOGGER = logging.getLogger("nexus.channel.wechat.consumer")

DEFAULT_STREAM = "nexus.events"
DEFAULT_GROUP = "wechat"
DEFAULT_SENT_TTL_SECONDS = 24 * 3600
RESPONSE_EVENT = "response.ready"
CLAIM_IDLE_MS = 120_000
_IN_FLIGHT = "in_flight"


@dataclass(frozen=True, kw_only=True)
class ConsumeStats:
    read: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    partial: int = 0
    unknown: int = 0
    #: 因"现在不方便发"而被推后重试的条目数（不 ACK）
    deferred: int = 0

    def merge(self, other: ConsumeStats) -> ConsumeStats:
        return ConsumeStats(
            read=self.read + other.read,
            sent=self.sent + other.sent,
            skipped=self.skipped + other.skipped,
            failed=self.failed + other.failed,
            partial=self.partial + other.partial,
            unknown=self.unknown + other.unknown,
            deferred=self.deferred + other.deferred,
        )


@dataclass
class _Deferral:
    """一条被推后重试的条目。内存态，重启即丢——条目本身还在 PEL 里，
    重投时会重新开始计时，不需要持久化。"""

    first_at: float
    next_at: float
    reason: str
    attempts: int = 1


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
        tenant_id: str = "t1",
        sticker_daily_limit: int = 4,
        batch: int = 10,
        block_ms: int = 1000,
        sent_ttl_seconds: int = DEFAULT_SENT_TTL_SECONDS,
        breaker: CircuitBreaker | None = None,
        rate_guard: ConversationRateGuard | None = None,
        source_preflight: Callable[[dict[str, Any]], bool] | None = None,
        voice_sender: Callable[[str, str], SendResult] | None = None,
        voice_pilot_sender: Callable[[str, str, dict[str, Any]], SendResult] | None = None,
        defer_retry_seconds: float = 15.0,
        defer_max_seconds: float = 300.0,
    ) -> None:
        self._redis = redis_client
        self._sender = sender
        self._stream = stream
        self._group = group
        self._consumer = consumer_name
        self._instance = channel_instance_id
        self._tenant_id = tenant_id
        self._batch = batch
        self._block_ms = block_ms
        self._sent_ttl = sent_ttl_seconds
        self._breaker = breaker or CircuitBreaker()
        self._rate_guard = rate_guard or ConversationRateGuard(
            redis_client, instance=channel_instance_id
        )
        self._source_preflight = source_preflight
        #: 语音发送器（``VoiceSender.send``）。None 或未启用时，``ext.voice``
        #: 只是提示，正文照常按文字发送——**降级方向永远是文字**。
        self._voice = voice_sender
        self._voice_pilot = voice_pilot_sender
        self._defer_retry = defer_retry_seconds
        self._defer_max = defer_max_seconds
        self._deferred: dict[str, _Deferral] = {}
        self._claim_cursor = "0-0"
        self._next_claim_at = 0.0
        self._stickers = StickerDeliveryJournal(
            redis_client,
            tenant=tenant_id,
            instance=channel_instance_id,
            daily_limit=sticker_daily_limit,
        )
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
        for entry_id, fields in self._read_abandoned():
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
        group_ready = False
        try:
            while not stopper.is_set():
                try:
                    if not group_ready:
                        self.ensure_group()
                        group_ready = True
                    stats = self.run_once()
                except redis.RedisError as exc:
                    LOGGER.warning("出站 Redis 暂不可用，将重试：%s", type(exc).__name__)
                    stopper.wait(idle_wait_seconds)
                    continue
                # read == deferred 说明这一轮只读到"还没到重试时间"的条目，
                # 没有实际进展，照常歇一下，避免空转。
                if stats.read == 0 or stats.read == stats.deferred:
                    stopper.wait(idle_wait_seconds)
        except KeyboardInterrupt:
            LOGGER.info("收到中断，退出消费")
        finally:
            LOGGER.info("出站消费停止：%s", self.consumed)

    # ------------------------------------------------------------------ 内部
    def _read_abandoned(self) -> list[tuple[str, dict[str, Any]]]:
        now = time.monotonic()
        if now < self._next_claim_at:
            return []
        self._next_claim_at = now + 5
        try:
            result = self._redis.xautoclaim(
                self._stream,
                self._group,
                self._consumer,
                CLAIM_IDLE_MS,
                start_id=self._claim_cursor,
                count=self._batch,
            )
        except redis.RedisError:
            LOGGER.warning("接管旧消费者的待处理响应失败", exc_info=True)
            return []
        cursor, entries = cast("tuple[str, list[tuple[str, dict[str, Any]]]]", result[:2])
        self._claim_cursor = cursor
        return entries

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
        try:
            return self._process_entry(entry_id, fields)
        except redis.RedisError:
            LOGGER.warning("发送状态存储不可用，保留待处理响应：entry=%s", entry_id, exc_info=True)
            return ConsumeStats(read=1, skipped=1, deferred=1)

    def _process_entry(self, entry_id: str, fields: dict[str, Any]) -> ConsumeStats:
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
        texts = _extract_texts(payload)
        stickers = _extract_stickers(payload)
        if not conversation_id or not (texts or stickers):
            LOGGER.warning("响应缺少会话或正文，跳过：entry=%s", entry_id)
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)

        if _is_expired(payload):
            LOGGER.warning("响应已过期，放弃已生成回复：conversation=%s", conversation_id)
            self._deferred.pop(entry_id, None)
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)

        response_id = str(payload.get("response_id") or payload.get("idempotency_key") or "")
        if response_id and self._was_sent(response_id):
            LOGGER.debug("已发送过，跳过：%s", response_id)
            self._deferred.pop(entry_id, None)
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)

        if not self._breaker.allow():
            # 熔断中：**ACK 掉并丢弃**，故意不做"留着冷却后补发"。
            #
            # 留着看起来更"负责"，实际是给恢复瞬间埋一颗雷：冷却结束时
            # 积压会一次性刷出去，而"冷却之后突然连发三条"正是最典型的
            # 风控特征。何况一条 30 分钟后才发出的聊天回复本身已经没意义。
            # 代价是丢一条已经生成好的回复——比触发风控便宜得多。
            LOGGER.error(
                "熔断中，丢弃本条（不再补发）：conversation=%s entry=%s",
                conversation_id,
                entry_id,
            )
            self._deferred.pop(entry_id, None)
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)

        gate = self._deferral_gate(entry_id, conversation_id)
        if gate is not None:
            return gate

        previous = self._breaker.state
        sent_parts = 0
        previously_sent_parts = 0
        declined_parts = 0
        skipped_parts = 0
        defer_reason = ""
        ext = payload.get("ext")
        source_fence_required = (
            isinstance(ext, dict) and ext.get("memory_source_fence_required") is True
        )
        refs = ext.get("memory_source_refs") if isinstance(ext, dict) else ()
        role_protected = isinstance(refs, list) and any(
            isinstance(ref, str) and ref.startswith("persona_role:") for ref in refs
        )
        source_fence_required = source_fence_required or role_protected
        final_check = partial(self._final_role_preflight, payload) if role_protected else None
        voice_hint = _voice_hint(payload)
        if voice_hint is not None:
            LOGGER.info(
                "voice.dispatch response_id=%r entry_id=%r at_unix=%.3f",
                response_id,
                entry_id,
                time.time(),
            )
        voice_requested = voice_hint is not None and (
            self._voice is not None or self._voice_pilot is not None
        )
        if voice_hint is not None and not voice_requested:
            LOGGER.warning(
                "平台要求这段用语音回，但通道未启用语音发送，按文字发送：%s",
                conversation_id,
            )
        explicit_group_voice = (
            voice_hint is not None
            and voice_hint.get("conversation_kind") == "group"
            and voice_hint.get("requested") == "true"
            and str(conversation_id).endswith("@chatroom")
        )
        # 文字在前、表情在后：一条"文字 + 表情"的回复里，表情是收尾的那个动作。
        jobs: list[tuple[str, str]] = [("text", text) for text in texts]
        jobs += [("sticker", md5) for md5 in stickers]
        # 引用只在**第一段文字**上生效：微信的引用是"带着那张卡片发一条"，
        # 分条时把它挂在第一条上最符合阅读顺序，后续几条就是接着说。
        quote_text = ""
        quote_target_id, quote_target_text = _quote_target(payload)
        if quote_target_id:
            quote_text = quote_target_text or self._sender.quote_target(quote_target_id)
            if not quote_text:
                LOGGER.info("引用目标取不到，改普通发送：message_id=%s", quote_target_id)
        # 真 @ 与引用同一条规矩：只挂在**第一段文字**上（分条时其余几条是接着说）。
        mention_ids = _mention_targets(payload)
        for index, (kind, value) in enumerate(jobs):
            part_key = f"{response_id}#{index}" if response_id else ""
            if not part_key and kind == "text":
                # 旧事件可能没有 response_id，仍可按原 Stream 条目保护重放。
                part_key = f"stream:{self._stream}:{entry_id}#{index}"
            status_key = self._sent_key(part_key) if part_key else ""
            # 真 @ 只挂第一段文字：分条时后续几条是"接着说"，每条都 @ 一遍就成了刷屏。
            at_ids = mention_ids if (kind == "text" and index == 0) else ()
            prior = self._redis.get(status_key) if status_key else None
            if prior in (_IN_FLIGHT, _IN_FLIGHT.encode()):
                return self._report_unknown(
                    entry_id,
                    part_key,
                    sent_parts + previously_sent_parts,
                    detail="previous_attempt_unresolved",
                )
            if prior is not None:
                # 崩溃/重投后重进：已经发出去的段绝不再发一遍
                LOGGER.debug("该段已发送过，跳过：%s", part_key)
                previously_sent_parts += 1
                continue

            if source_fence_required:
                if self._source_preflight is None:
                    LOGGER.error(
                        "响应要求来源校验但通道未配置校验器，拒绝发送：response_id=%s",
                        response_id,
                    )
                    self._ack(entry_id)
                    return ConsumeStats(read=1, skipped=1)
                try:
                    source_is_valid = self._source_preflight(payload)
                except SourcePreflightRejectedError as exc:
                    LOGGER.error(
                        "响应来源校验被拒绝，放弃发送：response_id=%s error_type=%s",
                        response_id,
                        type(exc).__name__,
                    )
                    self._ack(entry_id)
                    return ConsumeStats(read=1, skipped=1)
                except SourcePreflightUnavailableError as exc:
                    self._note_skip(
                        entry_id,
                        conversation_id,
                        len(jobs),
                        sent_parts,
                        reason=f"source_preflight_unavailable:{type(exc).__name__}",
                    )
                    return ConsumeStats(read=1, skipped=1, deferred=1)
                if not source_is_valid:
                    LOGGER.warning("响应来源已失效，拒绝发送：response_id=%s", response_id)
                    self._deferred.pop(entry_id, None)
                    self._ack(entry_id)
                    return ConsumeStats(read=1, skipped=1)

            # 最后一道闸：按**实际条数**限速。平台配额按"决策"计数，
            # 分条一次决策会发 3 条，等于给配额开了个后门。
            if not self._rate_guard.allow(str(conversation_id)):
                LOGGER.error(
                    "会话速率超限，丢弃本条（不再补发）：conversation=%s part=%d/%d",
                    conversation_id,
                    index + 1,
                    len(jobs),
                )
                self._ack(entry_id)
                return ConsumeStats(read=1, skipped=1)

            if kind == "text":
                # 先登记发送意图，进程中断后凭该记录将此段交由人工核对。
                if not self._redis.set(status_key, _IN_FLIGHT, nx=True):
                    self._note_skip(
                        entry_id, conversation_id, len(jobs), sent_parts, reason="attempt_reserved"
                    )
                    return ConsumeStats(read=1, skipped=1, deferred=1)
                can_speak_to_requester = (
                    explicit_group_voice
                    and voice_hint is not None
                    and at_ids == (voice_hint.get("requester_id"),)
                )
                with submission_guard(final_check):
                    result = self._send_text_part(
                        str(conversation_id),
                        value,
                        quote_text=quote_text if index == 0 else "",
                        voice_requested=voice_requested
                        and index == 0
                        and (
                            (self._voice_pilot is None and not quote_text)
                            or (
                                self._voice_pilot is not None
                                and len(texts) == 1
                                and (not at_ids or can_speak_to_requester)
                                and (not quote_target_id or explicit_group_voice)
                            )
                        ),
                        at_ids=at_ids,
                        payload=payload,
                    )
                if not result.ok and (result.declined or result.skipped or result.retryable):
                    self._redis.delete(status_key)
            else:
                with submission_guard(final_check):
                    result = self._stickers.send(
                        self._sender,
                        part_key=part_key,
                        conversation=str(conversation_id),
                        md5=value,
                    )
            if result.declined:
                # 主动放弃（表情没启用 / 面板上认不准）。既不算失败也不算待重试，
                # 但**必须留痕**：否则"她为什么没发表情"永远查不到。
                LOGGER.info(
                    "放弃这一段：conversation=%s part=%d/%d kind=%s detail=%s",
                    conversation_id,
                    index + 1,
                    len(jobs),
                    kind,
                    result.detail,
                )
                declined_parts += 1
                continue
            if result.skipped:
                # 本轮跳过（全屏保护等）是护栏生效，不是通道坏了。
                # 算成失败会让一次看视频就触发熔断。
                #
                # 但也**绝不能 ACK**：这是"等下再发"，不是"这条不用发了"。
                # 之前这里 break 后走到 sent_parts == 0 分支直接 ACK，
                # 结果是用户开着全屏时问的话永远得不到回复，日志里只有一行 INFO。
                skipped_parts += 1
                defer_reason = result.detail
                break
            if result.ok:
                self._breaker.record_success()
                self._rate_guard.record(str(conversation_id))
            else:
                self._breaker.record_failure()

            if not result.ok and not result.retryable:
                return self._report_unknown(
                    entry_id, part_key, sent_parts + previously_sent_parts, detail=result.detail
                )

            if not result.ok:
                LOGGER.error(
                    "发送失败（不 ACK，留待重试）：conversation=%s part=%d/%d detail=%s",
                    conversation_id,
                    index + 1,
                    len(jobs),
                    result.detail,
                )
                self._note_skip(
                    entry_id, conversation_id, len(jobs), sent_parts, reason=result.detail
                )
                return ConsumeStats(read=1, failed=1, deferred=1)

            if part_key:
                self._remember_sent(part_key)
            if kind == "text" and result.confirmed and not result.dry_run:
                self._stickers.record_reply(response_id, str(conversation_id))
            sent_parts += 1

        if self._breaker.state is not previous:
            LOGGER.error(
                "发送熔断器 %s -> %s（连续失败 %d 次，冷却 %ss）",
                previous,
                self._breaker.state,
                self._breaker.consecutive_failures,
                self._breaker.cooldown_seconds,
            )

        if skipped_parts:
            # 有段被跳过：不 ACK、进重试表。已发出的段靠 part_key 幂等，
            # 重试时只会补齐缺的那几段，不会重复。
            self._note_skip(entry_id, conversation_id, len(jobs), sent_parts, reason=defer_reason)
            return ConsumeStats(read=1, skipped=1, deferred=1)

        if sent_parts + previously_sent_parts == 0:
            LOGGER.info("本轮未发送（跳过或已发过）：conversation=%s", conversation_id)
            self._deferred.pop(entry_id, None)
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)

        self._deferred.pop(entry_id, None)

        if response_id:
            self._remember_sent(response_id)
        self._favorite_requested(payload, conversation_id)
        self._ack(entry_id)
        LOGGER.info(
            "回复发送完成 -> %s（成功 %d 段，放弃 %d 段）",
            conversation_id,
            sent_parts + previously_sent_parts,
            declined_parts,
        )
        if declined_parts:
            return ConsumeStats(read=1, partial=1)
        return ConsumeStats(read=1, sent=1)

    def _final_role_preflight(self, payload: dict[str, Any]) -> SendResult | None:
        try:
            if self._source_preflight is not None and self._source_preflight(payload):
                return None
        except SourcePreflightUnavailableError:
            return SendResult(ok=False, detail="persona_role_preflight_unavailable", skipped=True)
        except SourcePreflightRejectedError:
            pass
        return SendResult(
            ok=False, detail="persona_role_preflight_denied", declined=True, retryable=False
        )

    def _send_text_part(
        self,
        conversation_id: str,
        text: str,
        *,
        quote_text: str,
        voice_requested: bool,
        at_ids: tuple[str, ...],
        payload: dict[str, Any] | None = None,
    ) -> SendResult:
        try:
            if voice_requested:
                if self._voice_pilot is not None and payload is not None:
                    result = self._voice_pilot(conversation_id, text, payload)
                elif self._voice is not None:
                    result = self._voice(conversation_id, text)
                else:
                    return self._sender.send_text(
                        conversation_id, text, mention_channel_user_ids=at_ids
                    )
                if result.ok or result.skipped or not result.retryable:
                    return result
                LOGGER.info("本段改发文字（语音未发出）：%s", result.detail)
            if quote_text:
                result = self._sender.send_quote(conversation_id, text, quote_text)
                if result.ok or result.skipped or not result.retryable:
                    return result
                LOGGER.warning("引用发送失败，退回普通发送：%s", result.detail)
            return self._sender.send_text(conversation_id, text, mention_channel_user_ids=at_ids)
        except Exception as exc:
            LOGGER.error("发送后端报错：error_type=%s", type(exc).__name__)
            return SendResult(ok=False, retryable=False, detail="text_sender_exception")

    def _report_unknown(
        self, entry_id: str, part_key: str, earlier_parts: int, *, detail: str
    ) -> ConsumeStats:
        LOGGER.error(
            "发送结果不确定，需要人工核对：entry=%s part=%s detail=%s",
            entry_id,
            part_key,
            detail,
        )
        self._deferred.pop(entry_id, None)
        self._ack(entry_id)
        return ConsumeStats(read=1, failed=1, unknown=1, partial=int(earlier_parts > 0))

    # ------------------------------------------------------------- 推后重试
    def _deferral_gate(self, entry_id: str, conversation_id: Any) -> ConsumeStats | None:
        """返回 None 表示"该发了"；否则返回本轮结果（都不 ACK）。"""
        state = self._deferred.get(entry_id)
        if state is None:
            return None
        now = time.monotonic()
        waited = now - state.first_at
        if waited >= self._defer_max:
            # 放弃必须留痕：静默丢弃正是这条路径原来的毛病。
            LOGGER.warning(
                "持续 %.0fs 无法发送，放弃这条已生成的回复：conversation=%s entry=%s "
                "最后失败原因=%s",
                waited,
                conversation_id,
                entry_id,
                state.reason,
            )
            self._deferred.pop(entry_id, None)
            self._ack(entry_id)
            return ConsumeStats(read=1, skipped=1)
        if now < state.next_at:
            return ConsumeStats(read=1, skipped=1, deferred=1)
        return None

    def _note_skip(
        self, entry_id: str, conversation_id: Any, parts: int, sent: int, *, reason: str
    ) -> None:
        now = time.monotonic()
        state = self._deferred.get(entry_id)
        if state is None:
            self._deferred[entry_id] = _Deferral(
                first_at=now, next_at=now + self._defer_retry, reason=reason, attempts=1
            )
            LOGGER.info(
                "本轮不发，稍后重试：conversation=%s 共 %d 段、已发 %d 段，%.0fs 后再试",
                conversation_id,
                parts,
                sent,
                self._defer_retry,
            )
            return
        state.attempts += 1
        state.reason = reason
        # 退避：越挡越久，避免一直全屏时把日志刷满
        backoff = min(self._defer_retry * state.attempts, self._defer_max / 4)
        state.next_at = now + backoff
        LOGGER.info(
            "仍然不便发送，继续等待：conversation=%s 第 %d 次尝试，%.0fs 后再试",
            conversation_id,
            state.attempts,
            backoff,
        )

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
        scope = payload.get("scope")
        if isinstance(scope, dict) and scope.get("tenant_id") not in (None, self._tenant_id):
            return True
        return channel.get("channel_instance_id") != self._instance

    def _was_sent(self, response_id: str) -> bool:
        return bool(self._redis.exists(self._sent_key(response_id)))

    def _remember_sent(self, response_id: str) -> None:
        try:
            self._redis.set(self._sent_key(response_id), "1", ex=self._sent_ttl)
        except redis.RedisError as exc:
            LOGGER.warning(
                "发送确认标记写入失败：id=%s error_type=%s", response_id, type(exc).__name__
            )

    def _sent_key(self, response_id: str) -> str:
        return f"nexus:sent:{self._instance}:{response_id}"

    def _favorite_requested(self, payload: dict[str, Any], conversation_id: str) -> None:
        """平台判定"这张值得收"时，在 ``ext.sticker_favorites`` 里点名。

        **在回复发完之后做**，而且**永不重试**：收藏是永久性账号改动，
        失败只记日志（重试等于再右键一次，菜单可能叠在一起）。
        """
        ext = payload.get("ext")
        if not isinstance(ext, dict):
            return
        wanted = ext.get("sticker_favorites")
        if not isinstance(wanted, list) or not wanted:
            return
        for value in wanted:
            md5 = str(value or "").strip().lower()
            if not md5:
                continue
            try:
                result = self._sender.favorite_sticker(conversation_id, md5)
            except Exception as exc:  # 收藏失败绝不能影响已经发出去的回复
                LOGGER.warning("表情收藏异常：md5=%s error_type=%s", md5[:8], type(exc).__name__)
                continue
            if result.ok:
                LOGGER.info("表情收藏完成：md5=%s detail=%s", md5[:8], result.detail)
            else:
                LOGGER.warning(
                    "表情收藏未完成：md5=%s detail=%s declined=%s skipped=%s",
                    md5[:8],
                    result.detail,
                    result.declined,
                    result.skipped,
                )

    def _ack(self, entry_id: str) -> None:
        try:
            self._redis.xack(self._stream, self._group, entry_id)
        except redis.RedisError as exc:
            LOGGER.warning("ACK 失败：%s", exc)


def _extract_texts(payload: dict[str, Any]) -> list[str]:
    """取出要发的每一段文本。

    **每段就是一条独立的微信消息**（W3 分条）：契约的 ``content_parts``
    本来就是数组，以前只是一个元素所以看着像"拼成一条"。
    """
    parts = payload.get("content_parts")
    if not isinstance(parts, list):
        return []
    return [
        str(part["text"]).strip()
        for part in parts
        if isinstance(part, dict) and part.get("type") == "text" and part.get("text")
    ]


#: 表情分段的 ``media_ref`` 前缀。用 ``image`` 段 + 这个前缀表达"发一张原生表情"，
#: 不新增契约字段：契约里 ``OutboundPart.image.media_ref`` 本来就是自由字符串，
#: 而通道要的是"哪张表情"，不是"一个上传过的媒体引用"。
STICKER_PREFIX = "sticker:"


def _mention_targets(payload: dict[str, Any]) -> tuple[str, ...]:
    """平台要求"真 @ 某个人"时返回那人的 channel_user_id；否则空元组。

    只取身份，**不取名字**：同一个人在不同群里可能叫不同名字，名字必须由
    通道按该群的成员表解析（``members.GroupMembers``）。平台只负责决定"@ 谁"。
    """
    raw = payload.get("mentions")
    if not isinstance(raw, list):
        return ()
    found: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        user_id = item.get("channel_user_id")
        if isinstance(user_id, str) and user_id.strip():
            found.append(user_id.strip())
    return tuple(dict.fromkeys(found))


def _quote_target(payload: dict[str, Any]) -> tuple[str, str]:
    """平台要求"引用某条消息回复"时返回 ``(message_id, 原文)``；否则两个空串。

    引用是**平台决定的**（它知道这句话在接哪条），通道只负责执行。
    原文优先用平台下发的 ``ext.quote_target_text``：按 ``local_id`` 反查在跨分片
    时会撞上同号异消息。
    """
    reply_to = payload.get("reply_to")
    if not isinstance(reply_to, dict) or reply_to.get("quote") is not True:
        return "", ""
    message_id = reply_to.get("message_id")
    if not isinstance(message_id, str):
        return "", ""
    ext = payload.get("ext")
    raw = ext.get("quote_target_text") if isinstance(ext, dict) else None
    return message_id, visible_text(raw) if isinstance(raw, str) else ""


#: 平台用 ``ext.voice`` 表达「这一段请用语音发」。
#:
#: 为什么不新增契约字段：契约的 ``content_parts`` 里 ``voice`` 段需要一个
#: ``media_ref``（一段已上传的音频），而我们的音频是**通道现场合成**的——
#: 平台上没有这个对象。``ext`` 本来就是自由扩展区（表情前缀、引用原文、
#: 记忆来源都走它），放在这里不必动跨语言契约。
VOICE_EXT_KEY = "voice"


def _voice_hint(payload: dict[str, Any]) -> dict[str, Any] | None:
    ext = payload.get("ext")
    if not isinstance(ext, dict):
        return None
    voice = ext.get(VOICE_EXT_KEY)
    return voice if isinstance(voice, dict) and voice.get("mode") == "voice" else None


def _extract_stickers(payload: dict[str, Any]) -> list[str]:
    """取出要发的表情（md5）。"""
    parts = payload.get("content_parts")
    if not isinstance(parts, list):
        return []
    found: list[str] = []
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "image":
            continue
        ref = str(part.get("media_ref") or "")
        if not ref.startswith(STICKER_PREFIX):
            LOGGER.info("微信通道跳过不支持的普通图片出站分段")
            continue
        md5 = ref[len(STICKER_PREFIX) :].strip().lower()
        if len(md5) == 32 and all(ch in "0123456789abcdef" for ch in md5):
            found.append(md5)
    return found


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
