"""会话速率护栏的分档测试。

护栏按会话类型取不同上限：同一句数在私聊是聊天、在群里是刷屏。
判据是微信群的 chat_id 后缀（`@chatroom`），**故意不从 payload 取**——
它是最后一道闸，不该依赖上游告诉它这是什么会话。
"""

from __future__ import annotations

from nexus_channel_wechat.rate_guard import (
    DIRECT_LIMIT,
    GROUP_LIMIT,
    RateGuardConfig,
    is_group,
)


def test_private_chat_is_not_group() -> None:
    assert is_group("wxid_zmc0nknlz49h22") is False


def test_group_chat_is_group() -> None:
    assert is_group("45019369125@chatroom") is True


def test_limit_is_picked_by_chat_type() -> None:
    config = RateGuardConfig()

    assert config.limit_for("wxid_zmc0nknlz49h22") is DIRECT_LIMIT
    assert config.limit_for("45019369125@chatroom") is GROUP_LIMIT


def test_private_is_looser_than_group() -> None:
    """私聊必须比群聊宽：私聊每句都是对方挑起的来回，群聊里连发更显眼。"""
    assert DIRECT_LIMIT.per_hour > GROUP_LIMIT.per_hour
    assert DIRECT_LIMIT.per_minute >= GROUP_LIMIT.per_minute


def test_both_limits_stay_above_rhythm_ceiling() -> None:
    """两侧上限都必须高于 rhythm 档位能给出的持续速率，否则它就成了真正的瓶颈。

    `rhythm.gate()` 是 sleep 不丢弃，`natural` 档 6 条/120 秒 + 冷却 30~75 秒，
    持续速率大约 100~180 条/小时。护栏留在几十条/小时会让用户撞上静默丢消息
    ——这正是 2026-10-31 私聊那次事故的形状。
    """
    assert DIRECT_LIMIT.per_hour >= 180
    assert GROUP_LIMIT.per_hour >= 100
