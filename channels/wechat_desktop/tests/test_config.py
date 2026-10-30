"""通道配置读取的边界行为。

两条都是真实踩过的坑，写测试锁死，避免将来被"简化"回去：

* ``.env`` 里的空占位（``NEXUS_CHANNEL_REDIS_URL=``）曾经被当成有效值，
  于是 url 变成空串，出站消费静默连不上、也不报错；
* 白名单填的是**会话 chat_id**，私聊才是对方 wxid。填错不报错、只是
  什么都采集不到，属于最难查的一类故障。
"""

from __future__ import annotations

from nexus_channel_wechat.config import ChannelConfig


def test_empty_url_falls_back_to_default() -> None:
    """空字符串视同未设置：留空的占位行不该把 redis 连到空地址。"""
    config = ChannelConfig.from_env(
        {"NEXUS_CHANNEL_REDIS_URL": "", "NEXUS_CHANNEL_PLATFORM_URL": ""}
    )

    assert config.redis_url == "redis://127.0.0.1:6380/0"
    assert config.platform_url == "http://127.0.0.1:8000"


def test_poll_interval_falls_back_when_blank() -> None:
    """数值字段同样：空值会让 float("") 直接抛 ValueError。"""
    config = ChannelConfig.from_env({"NEXUS_CHANNEL_POLL_INTERVAL_SECONDS": ""})

    assert config.poll_interval_seconds == 2.0


def test_whitelist_splits_and_strips() -> None:
    config = ChannelConfig.from_env({"NEXUS_CHANNEL_WHITELIST": " wxid_a , wxid_b ,, "})

    assert config.whitelist == ("wxid_a", "wxid_b")


def test_whitelist_empty_means_everything() -> None:
    config = ChannelConfig.from_env({"NEXUS_CHANNEL_WHITELIST": ""})

    assert config.whitelist == ()


def test_self_identity_is_kept_verbatim() -> None:
    """self_wxid 参与"这条是不是我说的"判断，不能被截断或规范化。"""
    config = ChannelConfig.from_env({"NEXUS_CHANNEL_SELF_WXID": "wxid_nnl7suo7iwyd22"})

    assert config.self_wxid == "wxid_nnl7suo7iwyd22"


def test_rhythm_rejects_unknown_level() -> None:
    try:
        ChannelConfig.from_env({"NEXUS_CHANNEL_RHYTHM": "turbo"})
    except ValueError as exc:
        assert "turbo" in str(exc)
    else:  # pragma: no cover - 明确失败比静默降级好
        raise AssertionError("未知节奏档位必须报错")
