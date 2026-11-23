"""发送配额（W2）。

**为什么需要它**：通道侧已有的护栏（rhythm / 打字时延 / 发前硬校验）解决的是
"单次像不像人"，解决不了"一天像不像人"。程序可以在对方每句话后面立刻跟一句，
一小时跟二十句，而这个——不是单次发送的样子——才是最典型的风控特征。

但"一小时二十句"是不是异常，取决于**在哪儿说**：私聊里那是正常聊天，群聊里
那是刷屏。所以配额按 ``SendKind``（谁发起）× ``SendScope``（私聊/群聊）分账，
见 ``SendScope`` 的说明。

**为什么放在领域层**：判定必须是纯函数（``records + now -> decision``），
不读时钟、不查库。配额这种东西一旦掺进 IO，就没法用单测覆盖"刚好第 3 条"
和"跨小时重置"这类边界，而边界正是它全部的意义所在。

**窗口用滚动 24 小时 / 60 分钟，不用自然日**：自然日要处理时区，而"今天已经
发了 20 条"在凌晨 0 点重置的语义对风控毫无意义——对方看到的是一条时间轴。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError

#: 统计窗口。滚动窗口，与自然日无关。
HOUR = timedelta(hours=1)
DAY = timedelta(hours=24)


class SendKind(StrEnum):
    """这条消息是"对方找我"还是"我自己插话"。

    这个区分不是分类癖：两者被风控看待的严重程度差一个量级。
    被动回复是对方挑起的对话，主动发言是程序自己冒出来的。
    """

    PASSIVE = "passive"
    #: **自发发言**：没人点她，她自己接了话（群聊里的 ``continuation``）。
    #:
    #: 单独一类是因为它两头都不能算：按被动记，它没有"被点名"这个前提，
    #: 就变成"只要有人说话我就能说"；按主动记，``proactive_daily=1`` 会让她
    #: 连"对方接着说，她接着聊"都做不到。它的约束不是"一天能开口几次"，
    #: 而是**短时间内能不能再说一句**——见 ``ambient_*`` 那组配置。
    AMBIENT = "ambient"
    PROACTIVE = "proactive"


class SendScope(StrEnum):
    """这条消息发在哪种会话里。

    配额必须分这个轴，而且和 ``SendKind`` 是两个正交的维度：

    - 私聊里每一句都是对方挑起来的来回，一小时回二十句就是正常聊天；
    - 群聊里一小时回二十句是刷屏。

    把两者塞进同一个上限，只有两种结局：要么私聊被限制成哑巴，要么群聊
    变成话痨。W2 首版正是踩了这个坑——``passive_hourly=3`` 意味着私聊
    一小时只能说三句，实测时第四条直接被判 ``quota_exceeded``。
    """

    DIRECT = "direct"
    GROUP = "group"


class QuotaReason(StrEnum):
    OK = "ok"
    HOURLY_LIMIT = "hourly_limit"
    DAILY_LIMIT = "daily_limit"
    #: 自发发言的**短窗口**预算触顶（默认 60 秒 1 条）。
    #:
    #: 小时/天口径（群 150/500）兜不住"两分钟六条"——那个尺度上人才觉得吵。
    #: 所以多一层跟人的感受同尺度的限制，见 ``ambient_burst``。
    AMBIENT_BURST_LIMIT = "ambient_burst_limit"
    #: 自发发言的中窗口预算触顶（默认 10 分钟 3 条）。
    AMBIENT_WINDOW_LIMIT = "ambient_window_limit"
    PROACTIVE_DAILY_LIMIT = "proactive_daily_limit"
    PROACTIVE_TOO_SOON = "proactive_too_soon"
    #: 全局（跨所有会话）主动发言触顶。``PROACTIVE_DAILY_LIMIT`` 是"这个群"，
    #: 这个是"所有群加起来"。两者的关系是：单群限制决定她在一个群里多活跃，
    #: 全局限制负责**防止"多加几个群就线性放大"**——主动发言量是风控重点
    #: 关注的维度，它不该随群数量悄悄涨上去。
    PROACTIVE_GLOBAL_LIMIT = "proactive_global_limit"


@dataclass(frozen=True, kw_only=True)
class SendRecord(ValueObject):
    """一条已经发出去（或已进入发送队列）的流水。"""

    conversation_id: str
    sent_at: datetime
    kind: SendKind = SendKind.PASSIVE
    chars: int = 0

    def __post_init__(self) -> None:
        if not self.conversation_id:
            raise InvalidValueError("conversation_id 不能为空")
        if self.chars < 0:
            raise InvalidValueError("chars 不能为负", value=self.chars)


@dataclass(frozen=True, kw_only=True)
class SendQuotaConfig(ValueObject):
    """配额数值。

    全部围绕一个判据：**真人会不会这么干**。上限不是"美观数字"，是
    "再往上就不像人"的界。被动上限刻意留得比直觉宽——被 @ 了不回才是 bug，
    配额是用来兜住"回复风暴"（模型抽风、重试循环、分条后门）的，不是用来
    压抑正常对话的。

    私聊与群聊分开取值，理由见 ``SendScope``。私聊给到 300 条/小时：它已经高于
    ``rhythm`` 档位能给出的持续速率（`natural` 约 100~180 条/小时），也就是说这个
    数字实际不再约束行为，只剩"兜住回复风暴"的作用。真正管节奏的是通道侧的
    拟人节流（sleep）与 `rate_guard`（丢弃），两者必须同口径，否则平台放宽了也白搭。
    """

    direct_hourly: int = 300
    direct_daily: int = 1000
    group_hourly: int = 150
    group_daily: int = 500
    proactive_daily: int = 1
    proactive_min_gap_minutes: int = 120
    #: 跨所有会话的每日主动总次数上限。取 15 而不是 3：真实约束是单群 1 次/天，
    #: 这一条只是**兜底**，防止"群数量增加"把总量放大成不可控。
    proactive_global_daily: int = 15
    #: 自发发言的短窗口预算：``ambient_burst`` 条 / ``ambient_burst_window_seconds``。
    #:
    #: 取值来自实测而非直觉：2026-11-23 那个群里她两分钟说了六条，逐条看都"有理由"
    #: （两张图各评一句），合起来才是问题。人不会在一分钟里对同一个群自己开口两次。
    ambient_burst: int = 1
    ambient_burst_window_seconds: int = 60
    #: 自发发言的中窗口预算：10 分钟 3 条。短窗口管"别连着说"，
    #: 这一层管"别整段都是她在说"——两者是不同尺度，少一个都会漏。
    ambient_window_limit: int = 3
    ambient_window_minutes: int = 10

    def __post_init__(self) -> None:
        for name in (
            "direct_hourly",
            "direct_daily",
            "group_hourly",
            "group_daily",
            "proactive_daily",
            "proactive_min_gap_minutes",
            "ambient_burst",
            "ambient_window_limit",
        ):
            if getattr(self, name) < 0:
                raise InvalidValueError(f"{name} 不能为负", value=getattr(self, name))
        for name in ("ambient_burst_window_seconds", "ambient_window_minutes"):
            if getattr(self, name) <= 0:
                raise InvalidValueError(f"{name} 必须为正", value=getattr(self, name))

    def passive_limits(self, scope: SendScope) -> tuple[int, int]:
        """``(每小时, 每天)`` 两个上限。"""
        if scope is SendScope.DIRECT:
            return self.direct_hourly, self.direct_daily
        return self.group_hourly, self.group_daily


@dataclass(frozen=True, kw_only=True)
class SendQuotaDecision:
    allowed: bool
    reason: QuotaReason
    used_hourly: int
    used_daily: int
    limit: int

    @property
    def ok(self) -> bool:
        return self.allowed


class SendQuotaPolicy:
    """无状态：同一 ``records + kind + now`` 永远得到同一结论。"""

    def __init__(self, config: SendQuotaConfig | None = None) -> None:
        self._config = config or SendQuotaConfig()

    @property
    def config(self) -> SendQuotaConfig:
        return self._config

    def decide(
        self,
        records: Sequence[SendRecord],
        *,
        kind: SendKind,
        scope: SendScope,
        now: datetime,
        global_proactive_used: int | None = None,
    ) -> SendQuotaDecision:
        """``records`` 必须是**同一个会话**的流水，由调用方保证。

        策略不认识会话：它只回答"照这些流水看，现在还能不能再发一条"。
        让它自己去过滤会话会把"查哪些流水"的业务判断塞进领域层，
        而查询范围（窗口多长、要不要连主动一起算）本来就是调用方的决定。

        ``scope`` 是强制的关键字参数，不给默认值：调用方必须明确回答
        "这是私聊还是群聊"。默认成其中一个，等于把这个判断藏起来，
        而藏起来的判断正是上一次把私聊限成三句的原因。

        ``global_proactive_used`` 是**跨所有会话**的主动发言数，由调用方查好传进来
        （本类不读 IO）。``None`` 表示调用方没查，跳过全局检查——只有测试与
        调试入口会这么做，生产路径必须传。
        """
        config = self._config
        in_hour = [r for r in records if r.sent_at > now - HOUR]
        in_day = [r for r in records if r.sent_at > now - DAY]

        if kind is SendKind.PASSIVE or kind is SendKind.AMBIENT:
            hourly_limit, daily_limit = config.passive_limits(scope)
            if len(in_hour) >= hourly_limit:
                return self._deny(
                    QuotaReason.HOURLY_LIMIT,
                    used_hourly=len(in_hour),
                    used_daily=len(in_day),
                    limit=hourly_limit,
                )
            if len(in_day) >= daily_limit:
                return self._deny(
                    QuotaReason.DAILY_LIMIT,
                    used_hourly=len(in_hour),
                    used_daily=len(in_day),
                    limit=daily_limit,
                )
            if kind is SendKind.AMBIENT:
                breach = self._ambient_breach(records, now)
                if breach is not None:
                    limit = (
                        config.ambient_burst
                        if breach is QuotaReason.AMBIENT_BURST_LIMIT
                        else config.ambient_window_limit
                    )
                    return self._deny(
                        breach,
                        used_hourly=len(in_hour),
                        used_daily=len(in_day),
                        limit=limit,
                    )
            return SendQuotaDecision(
                allowed=True,
                reason=QuotaReason.OK,
                used_hourly=len(in_hour),
                used_daily=len(in_day),
                limit=daily_limit,
            )

        if (
            global_proactive_used is not None
            and global_proactive_used >= config.proactive_global_daily
        ):
            return self._deny(
                QuotaReason.PROACTIVE_GLOBAL_LIMIT,
                used_hourly=len(in_hour),
                used_daily=len(in_day),
                limit=config.proactive_global_daily,
            )

        proactive = [r for r in in_day if r.kind is SendKind.PROACTIVE]
        if len(proactive) >= config.proactive_daily:
            return self._deny(
                QuotaReason.PROACTIVE_DAILY_LIMIT,
                used_hourly=len(in_hour),
                used_daily=len(in_day),
                limit=config.proactive_daily,
            )
        if proactive:
            last = max(r.sent_at for r in proactive)
            gap = timedelta(minutes=config.proactive_min_gap_minutes)
            if now - last < gap:
                return self._deny(
                    QuotaReason.PROACTIVE_TOO_SOON,
                    used_hourly=len(in_hour),
                    used_daily=len(in_day),
                    limit=config.proactive_min_gap_minutes,
                )
        return SendQuotaDecision(
            allowed=True,
            reason=QuotaReason.OK,
            used_hourly=len(in_hour),
            used_daily=len(in_day),
            limit=config.proactive_daily,
        )

    def _ambient_breach(self, records: Sequence[SendRecord], now: datetime) -> QuotaReason | None:
        """自发发言的短/中窗口判定。两层都要过，缺一层就会漏掉一种尺度。

        ``records`` 里只有自发那几条算数：被人 @ 了、私聊里回话都不该占这份预算
        ——否则"三个人同时问我"会变成"我只能回一个"，那是另一个方向的 bug。
        """
        config = self._config
        ambient = [r for r in records if r.kind is SendKind.AMBIENT]
        burst_start = now - timedelta(seconds=config.ambient_burst_window_seconds)
        if len([r for r in ambient if r.sent_at > burst_start]) >= config.ambient_burst:
            return QuotaReason.AMBIENT_BURST_LIMIT
        window_start = now - timedelta(minutes=config.ambient_window_minutes)
        if len([r for r in ambient if r.sent_at > window_start]) >= config.ambient_window_limit:
            return QuotaReason.AMBIENT_WINDOW_LIMIT
        return None

    @staticmethod
    def _deny(
        reason: QuotaReason, *, used_hourly: int, used_daily: int, limit: int
    ) -> SendQuotaDecision:
        return SendQuotaDecision(
            allowed=False,
            reason=reason,
            used_hourly=used_hourly,
            used_daily=used_daily,
            limit=limit,
        )
