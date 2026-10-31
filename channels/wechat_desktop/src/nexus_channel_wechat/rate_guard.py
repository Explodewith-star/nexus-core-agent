"""会话级发送速率护栏（W3 补漏）。

**为什么平台侧配额不够**：配额按"决策"计数（一条 `chat_actions` 一行），
而 W3 的分条让一次决策可能发出 3 条真实消息。也就是说分条是一扇**绕过
配额的后门**：一小时 3 次决策可以变成 9 条消息。

而"同一会话短时间连发"恰好是最典型的风控特征。所以最后一道闸必须建在
**真正发送的那一侧**，按实际条数计数——它同时也能兜住重试、重投、
以及将来任何新的多段发送路径。

计数放在 Redis（通道已经在用），窗口是两个：1 分钟防连发、1 小时防刷量。
上限按私聊/群聊分档：同一句数在私聊是聊天，在群里是刷屏。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import redis

LOGGER = logging.getLogger("nexus.channel.wechat.rate_guard")


@dataclass(frozen=True)
class RateLimit:
    #: 窗口内最多几条。
    per_minute: int
    per_hour: int

    def __post_init__(self) -> None:
        if self.per_minute < 0 or self.per_hour < 0:
            raise ValueError("速率上限不能为负")


#: 私聊：300 条/小时已高于 rhythm 档位能给出的持续速率（natural 约 100~180 条/时），
#: 也就是说这道闸在私聊里实际不会先触发——它只负责兜住回复风暴。
#: 但**必须与平台配额同口径**：只放宽平台侧的话，这里会在 40 条/小时就 ERROR 丢弃。
DIRECT_LIMIT = RateLimit(per_minute=10, per_hour=300)
#: 群聊：同样高于 rhythm 的持续速率，即实际也不先触发。刷屏风险改由
#: rhythm 节流（sleep，不丢弃）+ 平台主动配额（1 条/天/群）兜。
#: 仍然保留一个比私聊更紧的每分钟上限——群里的连发比私聊更显眼。
GROUP_LIMIT = RateLimit(per_minute=8, per_hour=150)

#: 微信群的 chat_id 一律以这个后缀结尾（`xxx@chatroom`）。通道是微信专用的，
#: 这个判据放在这里而不是从 payload 里取，是因为它就是"最后一道闸"—
#: 不该依赖上游告诉它这是什么会话。
GROUP_SUFFIX = "@chatroom"


def is_group(conversation_id: str) -> bool:
    return conversation_id.endswith(GROUP_SUFFIX)


@dataclass(frozen=True)
class RateGuardConfig:
    direct: RateLimit = DIRECT_LIMIT
    group: RateLimit = GROUP_LIMIT

    def limit_for(self, conversation_id: str) -> RateLimit:
        return self.group if is_group(conversation_id) else self.direct


class ConversationRateGuard:
    """按会话统计真实发送条数。计数失败时**放行**（宁可多一条也不静默丢消息）。"""

    def __init__(
        self,
        client: redis.Redis,
        *,
        instance: str,
        config: RateGuardConfig | None = None,
    ) -> None:
        self._redis = client
        self._instance = instance
        self._config = config or RateGuardConfig()

    def allow(self, conversation_id: str) -> bool:
        """只检查，不计数。真正发出后再调 :meth:`record`。"""
        limit = self._config.limit_for(conversation_id)
        try:
            minute = self._count(self._minute_key(conversation_id))
            hour = self._count(self._hour_key(conversation_id))
        except redis.RedisError as exc:
            LOGGER.warning("速率检查失败，按允许处理：%s", exc)
            return True
        if minute >= limit.per_minute:
            LOGGER.error(
                "会话速率超限（每分钟）：conversation=%s 已发 %d 条，上限 %d",
                conversation_id,
                minute,
                limit.per_minute,
            )
            return False
        if hour >= limit.per_hour:
            LOGGER.error(
                "会话速率超限（每小时）：conversation=%s 已发 %d 条，上限 %d",
                conversation_id,
                hour,
                limit.per_hour,
            )
            return False
        return True

    def record(self, conversation_id: str) -> None:
        try:
            pipe = self._redis.pipeline()
            pipe.incr(self._minute_key(conversation_id))
            pipe.expire(self._minute_key(conversation_id), 60)
            pipe.incr(self._hour_key(conversation_id))
            pipe.expire(self._hour_key(conversation_id), 3600)
            pipe.execute()
        except redis.RedisError as exc:
            LOGGER.warning("速率计数失败（下一轮可能多发）：%s", exc)

    # ------------------------------------------------------------------ 内部
    def _count(self, key: str) -> int:
        value = self._redis.get(key)
        return int(value) if value else 0

    def _minute_key(self, conversation_id: str) -> str:
        return f"nexus:rate:{self._instance}:{conversation_id}:m"

    def _hour_key(self, conversation_id: str) -> str:
        return f"nexus:rate:{self._instance}:{conversation_id}:h"
