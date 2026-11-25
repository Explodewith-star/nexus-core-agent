"""她要不要把别人发的表情收进自己的架子——评分、额度、影子。

**为什么决策点在"回复之后"而不是"收到之时"**：评分里最重的一维是 reaction
（她看到这张图时的反应），而那件事只有在生成回复的那一次调用里才存在
（``sticker_like`` 与 ``noticed`` 同一个模式）。收到消息时打分，等于用"这图长什么样"
代替"她喜不喜欢"，而那正是要避免的。

**为什么默认影子 + 默认关闭**：收藏会在真账号上写 UI（右键 → 添加到表情），
是**永久性**改动。失败方向必须是"她判断了但没动"（可回滚、可审查），
而不是"她按未经验证的标准往收藏夹里塞东西"（不可撤回）。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from nexus.modules.conversation.application.ports import (
    StickerInboundQuery,
    StickerShelfQuery,
    StickerShelfWriter,
)
from nexus.modules.conversation.domain.sticker_shelf import (
    FavoriteReason,
    StickerLabel,
    StickerSource,
    StickerState,
    reaction_from_like,
    score_sticker,
)

#: 没信号时的中性分。**不能是 0**：0 会让"这一维缺失"变成"这一维否决"，
#: 于是任何一维接不上就再也收不了图——那是把增强项写成了硬依赖。
NEUTRAL = 0.5


@dataclass(frozen=True, kw_only=True)
class StickerCollectionConfig:
    enabled: bool = False
    """总开关。关掉时整条路径不存在（连影子记录都不写）。"""
    shadow: bool = True
    """只记 ``would_favorite``，不点面板。"""
    threshold: float = 0.6
    daily_limit: int = 5
    cool_hours: int = 2
    same_family_daily: int = 1
    """同一 ``scene`` 族每天最多收几张。只按总分取前 5，结果一定是 5 张同款。"""


class StickerCollectionService:
    """评分 → 落 ``agent_stickers`` → 返回"要交给通道去收藏"的 md5。"""

    def __init__(
        self,
        *,
        shelf: StickerShelfQuery,
        writer: StickerShelfWriter,
        inbound: StickerInboundQuery,
        config: StickerCollectionConfig,
        taste: Callable[[str], Awaitable[float]] | None = None,
        social: Callable[[str], Awaitable[float]] | None = None,
        budget: Callable[[], Awaitable[int]] | None = None,
        labels: Callable[[str], StickerLabel | None] | None = None,
    ) -> None:
        self._shelf = shelf
        self._writer = writer
        self._inbound = inbound
        self._config = config
        #: 标签相似度（她的口味）。缺省给中性分，不 veto。
        self._taste = taste
        #: 发送者亲密度（0~1）。缺省给中性分。
        self._social = social
        #: 剩余额度（真正写进面板那一侧计数）。缺省不限额。
        self._budget = budget
        #: 这张图的结构化标签（有标签时才能做"同族限 1"）。
        self._labels = labels

    async def evaluate(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        message_id: str,
        sender_channel_user_id: str,
        sticker_like: int,
        image_gist: str,
        now: datetime,
    ) -> tuple[str, ...]:
        """返回**这一轮要交给她去收藏**的 md5（空元组＝什么都不做）。

        永远返回空元组的情况：总开关关、这条消息里没有表情、额度用尽、
        全部低于阈值、或者影子模式。
        """
        config = self._config
        if not config.enabled:
            return ()
        md5s = await self._inbound.stickers_in(message_id)
        if not md5s:
            return ()

        reaction = reaction_from_like(sticker_like)
        taste_score = NEUTRAL
        if self._taste is not None and image_gist.strip():
            try:
                taste_score = await self._taste(image_gist)
            except Exception:
                # 口味匹配是增强项：算不出来就用中性分，不 veto。
                taste_score = NEUTRAL
        social_score = NEUTRAL
        if self._social is not None and sender_channel_user_id:
            try:
                social_score = await self._social(sender_channel_user_id)
            except Exception:
                social_score = NEUTRAL

        chosen: list[str] = []
        families: list[str] = []
        remaining = await self._remaining()
        for md5 in md5s:
            existing = await self._shelf.get(md5=md5)
            await self._writer.upsert_seen(
                md5=md5,
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                labels=None,
                source_kind=StickerSource.RECEIVED,
                source_message_id=message_id,
                source_identity_id=sender_channel_user_id,
                seen_at=now,
            )
            if existing is not None and existing.state is not StickerState.SHADOW:
                # 已经在架子上（收过或停用）：不重复决策，否则每天都会重算一遍。
                continue
            novelty = 0.3 if existing is not None else 1.0
            score, parts = score_sticker(
                reaction=reaction,
                taste=taste_score,
                novelty=novelty,
                social=social_score,
            )
            wanted = score >= config.threshold
            family = self._family(md5)
            if wanted and family and any(_same_family(item, family) for item in families):
                wanted = False
            if wanted and remaining <= 0:
                wanted = False
            if not wanted and existing is not None:
                # 已经有一条 shadow 记录且这次仍不够格：不必再写一次。
                continue
            state = StickerState.PENDING if wanted and not config.shadow else StickerState.SHADOW
            await self._writer.decide(
                md5=md5,
                score=score,
                score_parts=parts,
                reason_code=self._reason(reaction=reaction, taste=taste_score),
                decided_at=now,
                state=state,
                cool_until=(
                    now + timedelta(hours=config.cool_hours)
                    if state is StickerState.PENDING
                    else None
                ),
            )
            if state is StickerState.PENDING and not config.shadow:
                chosen.append(md5)
                if family:
                    families.append(family)
                remaining -= 1
        return tuple(chosen)

    async def _remaining(self) -> int:
        """今天还剩几张额度。

        **必须由调用方按"真正写进面板的条数"算**：在"决定收藏"这一侧计数，
        一次 UI 失败就会超过每日上限（与 send quota 同一个道理）。
        """
        if self._budget is None:
            return self._config.daily_limit
        try:
            return max(0, int(await self._budget()))
        except Exception:
            return 0

    def _family(self, md5: str) -> str:
        if self._labels is None:
            return ""
        label = self._labels(md5)
        return label.scene if label is not None else ""

    @staticmethod
    def _reason(*, reaction: float, taste: float) -> FavoriteReason:
        if reaction >= 0.7:
            return FavoriteReason.REACTION_HIGH
        if taste >= 0.7:
            return FavoriteReason.TASTE_MATCH
        return FavoriteReason.MANUAL


def _same_family(left: str, right: str) -> bool:
    from nexus.modules.conversation.domain.sticker_shelf import same_scene_family

    return same_scene_family(left, right)


def family_counts(labels: Mapping[str, StickerLabel | None]) -> dict[str, int]:
    """调试用：看看当前架子上的 scene 族分布（"是不是又全是同一类"）。"""
    counts: dict[str, int] = {}
    for label in labels.values():
        if label is None:
            continue
        counts[label.scene] = counts.get(label.scene, 0) + 1
    return counts


#: 允许外部只关心"要收藏哪些"，不关心内部顺序。
FavoriteIds = Sequence[str]
