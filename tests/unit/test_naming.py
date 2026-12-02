"""落库即学称呼（SpeakerNaming）。

真机（2026-11-23）：群里介绍「这是萝莉 你可以叫他少萝 @茶云」那条消息
刚好赶上生成失败，而观察挂在回复之后，于是整条记忆连别名一起被跳过——
第二天问「少萝是谁」，她答"没这个记录"。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from nexus.modules.conversation.application.naming import NamingObservation, SpeakerNaming
from nexus.modules.conversation.domain.alias import AliasBinding

NOW = datetime(2026, 11, 23, 14, 6, 33, tzinfo=UTC)
AGENT = "wxid_agent"
INSTANCE = "wx-1"


@dataclass
class FakeAliases:
    bounds: list[tuple[tuple[str, ...], str]] = field(default_factory=list)
    known: dict[str, str] = field(default_factory=dict)
    error: Exception | None = None

    async def bind(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        aliases: Sequence[str],
        channel_user_id: str,
        source_message_id: str,
        at: datetime,
    ) -> int:
        if self.error is not None:
            raise self.error
        self.bounds.append((tuple(aliases), channel_user_id))
        for alias in aliases:
            self.known.setdefault(alias, channel_user_id)
        return len(aliases)

    async def resolve(
        self, *, tenant_id: str, channel_instance_id: str, alias: str
    ) -> tuple[str, ...]:
        found = self.known.get(alias)
        return (found,) if found else ()

    async def aliases_of(
        self, *, tenant_id: str, channel_instance_id: str, channel_user_id: str
    ) -> Sequence[AliasBinding]:
        return tuple(
            AliasBinding(alias=alias, channel_user_id=user_id)
            for alias, user_id in self.known.items()
            if user_id == channel_user_id
        )


@dataclass
class FakeIdentities:
    calls: list[dict[str, object]] = field(default_factory=list)

    async def resolve(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        display_name: str | None = None,
    ) -> str:
        self.calls.append({"channel_user_id": channel_user_id, "display_name": display_name})
        return f"idn_{channel_user_id}"


def observation(**overrides: object) -> NamingObservation:
    base: dict[str, object] = {
        "tenant_id": "t1",
        "channel_type": "wechat_desktop",
        "channel_instance_id": INSTANCE,
        "message_id": "c-group-1:42",
        "sender_channel_user_id": "wxid_songyang",
        "occurred_at": NOW,
        "text": "",
        "mention_channel_user_ids": (),
        "display_name": None,
    }
    base.update(overrides)
    return NamingObservation(**base)  # type: ignore[arg-type]


async def test_self_intro_binds_to_the_speaker() -> None:
    aliases = FakeAliases()
    naming = SpeakerNaming(aliases=aliases, agent_channel_user_id=AGENT)

    await naming.observe(
        observation(text="我是松洋，你也可以叫我孬蛋，肥鱼师傅", display_name="李孬蛋")
    )

    # 「松洋」没有旁证（显示名是「李孬蛋」）→ 不收；「孬蛋」是显式命名 + 与显示名互相包含。
    assert aliases.bounds[0][0] == ("孬蛋", "李孬蛋")
    assert aliases.bounds[0][1] == "wxid_songyang"


async def test_introduction_binds_to_the_only_mentioned_person() -> None:
    aliases = FakeAliases()
    naming = SpeakerNaming(aliases=aliases, agent_channel_user_id=AGENT)

    await naming.observe(
        observation(
            text="@我真的不是肥鱼 给你介绍一下 这是萝莉 你可以叫他少萝 @茶云",
            sender_channel_user_id="wxid_owner",
            mention_channel_user_ids=(AGENT, "wxid_chayun"),
        )
    )

    assert aliases.bounds == [(("萝莉", "少萝"), "wxid_chayun")]


async def test_two_targets_never_guess() -> None:
    """一句里 @ 了两个人时，"这是谁"没有答案；绑错会一直错下去。"""
    aliases = FakeAliases()
    naming = SpeakerNaming(aliases=aliases, agent_channel_user_id=AGENT)

    await naming.observe(
        observation(
            text="这是萝莉",
            mention_channel_user_ids=("wxid_a", "wxid_b"),
        )
    )

    assert aliases.bounds == []


async def test_display_name_is_stored_on_the_identity() -> None:
    identities = FakeIdentities()
    naming = SpeakerNaming(identities=identities, agent_channel_user_id=AGENT)

    await naming.observe(observation(display_name="茶云"))

    assert identities.calls == [{"channel_user_id": "wxid_songyang", "display_name": "茶云"}]


async def test_overlong_display_name_stays_out_of_the_alias_table() -> None:
    """截断一个长昵称会造出一个没人用过的假称呼；长名字只留在身份里。"""
    aliases = FakeAliases()
    naming = SpeakerNaming(aliases=aliases, agent_channel_user_id=AGENT)

    await naming.observe(observation(display_name="一只特别特别长的鲸鱼宝宝昵称"))

    assert aliases.bounds == []


async def test_group_equivalence_does_not_write_an_alias_without_a_target() -> None:
    aliases = FakeAliases(known={"老鹅": "goose", "星语": "other"})
    naming = SpeakerNaming(aliases=aliases, agent_channel_user_id=AGENT)
    await naming.observe(
        NamingObservation(
            tenant_id="t1",
            channel_type="wechat",
            channel_instance_id=INSTANCE,
            message_id="m1",
            sender_channel_user_id="speaker",
            occurred_at=NOW,
            text="星语就是老鹅",
            group=True,
        )
    )
    assert aliases.bounds == []


async def test_equivalent_pair_binds_both_sides_when_one_resolves() -> None:
    aliases = FakeAliases(known={"洋哥": "wxid_songyang"})
    naming = SpeakerNaming(aliases=aliases, agent_channel_user_id=AGENT)

    await naming.observe(observation(text="洋哥就是松洋师傅"))

    assert (("洋哥", "松洋师傅"), "wxid_songyang") in aliases.bounds


async def test_repeated_display_name_is_not_rewritten() -> None:
    """同一个人说一百句不该写一百次同一个称呼。"""
    aliases = FakeAliases()
    naming = SpeakerNaming(aliases=aliases, agent_channel_user_id=AGENT)

    await naming.observe(observation(message_id="m1", display_name="茶云"))
    await naming.observe(observation(message_id="m2", display_name="茶云"))

    assert aliases.bounds == [(("茶云",), "wxid_songyang")]


async def test_bind_failure_is_swallowed() -> None:
    """学不会一个称呼不该影响收消息。"""
    aliases = FakeAliases(error=RuntimeError("db down"))
    naming = SpeakerNaming(aliases=aliases, agent_channel_user_id=AGENT)

    await naming.observe(observation(text="叫我蛋哥"))

    assert aliases.bounds == []
