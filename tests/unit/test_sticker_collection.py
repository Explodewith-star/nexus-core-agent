"""表情收藏决策：评分门槛、影子、额度、同族限制。

这些用例守的是"她为什么收这张"这条链**可解释**：分数怎么来、为什么没收、
影子模式下留下了什么。收错一张图很难被发现，收错的**模式**（永远只收同一类）
才是几周后才暴露的那种问题。
"""

from __future__ import annotations

from datetime import UTC, datetime

from nexus.modules.conversation.application.sticker_collection import (
    StickerCollectionConfig,
    StickerCollectionService,
)
from nexus.modules.conversation.domain.sticker_shelf import (
    FavoriteReason,
    StickerLabel,
    StickerRecord,
    StickerSource,
    StickerState,
)

NOW = datetime(2026, 11, 25, 21, 0, tzinfo=UTC)
MD5 = "34bf3a4fb091e3df11d7346aef56cd61"
OTHER = "66047f74cb583db50429ab876947eeaf"


class FakeShelf:
    """同时充当 query 与 writer。"""

    def __init__(self, *, existing: dict[str, StickerRecord] | None = None) -> None:
        self.rows: dict[str, StickerRecord] = dict(existing or {})
        self.seen: list[tuple[str, StickerSource]] = []
        self.decisions: list[tuple[str, float, StickerState, FavoriteReason, object]] = []

    async def get(self, *, md5: str) -> StickerRecord | None:
        return self.rows.get(md5)

    async def favorited(self, **kwargs: object) -> tuple[StickerRecord, ...]:
        del kwargs
        return tuple(self.rows.values())

    async def record_use(self, **kwargs: object) -> None:
        del kwargs

    async def count_favorited_since(self, **kwargs: object) -> int:
        del kwargs
        return 0

    async def upsert_seen(self, **kwargs: object) -> StickerRecord:
        md5 = str(kwargs["md5"])
        self.seen.append((md5, StickerSource(str(kwargs["source_kind"]))))
        record = self.rows.get(md5) or StickerRecord(
            md5=md5,
            state=StickerState.SHADOW,
            source_kind=StickerSource.RECEIVED,
            labels=None,
        )
        self.rows.setdefault(md5, record)
        return record

    async def decide(self, **kwargs: object) -> None:
        md5 = str(kwargs["md5"])
        self.decisions.append(
            (
                md5,
                float(str(kwargs["score"])),
                StickerState(str(kwargs["state"])),
                FavoriteReason(str(kwargs["reason_code"])),
                kwargs.get("cool_until"),
            )
        )
        self.rows[md5] = StickerRecord(
            md5=md5,
            state=StickerState(str(kwargs["state"])),
            source_kind=StickerSource.RECEIVED,
            labels=None,
            score=float(str(kwargs["score"])),
            reason_code=FavoriteReason(str(kwargs["reason_code"])),
        )

    async def mark_favorited(self, **kwargs: object) -> None:
        del kwargs

    async def disable(self, **kwargs: object) -> None:
        del kwargs


class FakeInbound:
    def __init__(self, md5s: tuple[str, ...]) -> None:
        self._md5s = md5s

    async def stickers_in(self, message_id: str) -> tuple[str, ...]:
        del message_id
        return self._md5s


def service(
    *,
    shelf: FakeShelf | None = None,
    md5s: tuple[str, ...] = (MD5,),
    enabled: bool = True,
    shadow: bool = False,
    threshold: float = 0.6,
    budget: int | None = None,
    labels: dict[str, StickerLabel] | None = None,
) -> tuple[StickerCollectionService, FakeShelf]:
    store = shelf or FakeShelf()

    async def _budget() -> int:
        return budget if budget is not None else 5

    return (
        StickerCollectionService(
            shelf=store,
            writer=store,
            inbound=FakeInbound(md5s),
            config=StickerCollectionConfig(
                enabled=enabled,
                shadow=shadow,
                threshold=threshold,
                daily_limit=5,
            ),
            budget=_budget,
            labels=(lambda md5: (labels or {}).get(md5)),
        ),
        store,
    )


async def evaluate(
    subject: StickerCollectionService, *, like: int = 3, gist: str = ""
) -> tuple[str, ...]:
    return await subject.evaluate(
        tenant_id="t1",
        channel_instance_id="wx-1",
        message_id="m1",
        sender_channel_user_id="u1",
        sticker_like=like,
        image_gist=gist,
        now=NOW,
    )


class TestCollection:
    async def test_disabled_service_does_nothing(self) -> None:
        subject, store = service(enabled=False)

        assert await evaluate(subject) == ()
        assert store.seen == []
        assert store.decisions == []

    async def test_message_without_stickers_is_ignored(self) -> None:
        subject, store = service(md5s=())

        assert await evaluate(subject) == ()
        assert store.decisions == []

    async def test_a_liked_sticker_is_favorited(self) -> None:
        subject, store = service()

        favorites = await evaluate(subject, like=3)

        assert favorites == (MD5,)
        assert store.seen == [(MD5, StickerSource.RECEIVED)]
        _, score, state, reason, cool_until = store.decisions[0]
        assert state is StickerState.PENDING
        assert reason is FavoriteReason.REACTION_HIGH
        assert score >= 0.6
        assert cool_until is not None

    async def test_a_sticker_she_does_not_care_about_is_only_watched(self) -> None:
        """无感就只留一行观察记录：不收、也不重复决策。"""
        subject, store = service()

        favorites = await evaluate(subject, like=0)

        assert favorites == ()
        assert store.decisions[0][2] is StickerState.SHADOW

    async def test_shadow_mode_records_but_never_asks_to_favorite(self) -> None:
        """影子模式的方向必须是"判断了但没动"——可回滚、可审查。"""
        subject, store = service(shadow=True)

        favorites = await evaluate(subject, like=3)

        assert favorites == ()
        assert store.decisions, "影子模式也要留下决策痕迹"
        assert store.decisions[0][2] is StickerState.SHADOW

    async def test_quota_exhausted_blocks_favoriting(self) -> None:
        subject, store = service(budget=0)

        assert await evaluate(subject, like=3) == ()
        assert store.decisions[0][2] is StickerState.SHADOW

    async def test_already_favorited_sticker_is_not_re_decided(self) -> None:
        """收过的不再重算：否则每天都会把同一张重新判一遍。"""
        store = FakeShelf(
            existing={
                MD5: StickerRecord(
                    md5=MD5,
                    state=StickerState.FAVORITED,
                    source_kind=StickerSource.PANEL,
                    labels=None,
                )
            }
        )
        subject, store = service(shelf=store)

        assert await evaluate(subject, like=3) == ()
        assert store.decisions == []

    async def test_only_two_favorites_when_daily_budget_is_two(self) -> None:
        subject, store = service(md5s=(MD5, OTHER, "c" * 32), budget=2)

        favorites = await evaluate(subject, like=3)

        assert len(favorites) == 2
        # 第三张仍然留一行决策（记成 shadow），否则"她见过但没收"就查不到了。
        assert len(store.decisions) == 3
        assert store.decisions[-1][2] is StickerState.SHADOW

    async def test_same_scene_family_is_capped_at_one_per_turn(self) -> None:
        """只按总分取前 N，结果一定是 N 张同款——同族限 1 才是多样性来源。"""
        labels = {
            MD5: StickerLabel(substitutes=("甲", "乙", "丙"), scene="被指责但不想认真回"),
            OTHER: StickerLabel(substitutes=("甲", "乙", "丙"), scene="被指责但懒得理你"),
        }
        subject, _store = service(md5s=(MD5, OTHER), labels=labels)

        favorites = await evaluate(subject, like=3)

        assert favorites == (MD5,)
