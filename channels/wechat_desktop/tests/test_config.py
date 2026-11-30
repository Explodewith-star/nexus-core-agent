"""通道配置读取的边界行为。

两条都是真实踩过的坑，写测试锁死，避免将来被"简化"回去：

* ``.env`` 里的空占位（``NEXUS_CHANNEL_REDIS_URL=``）曾经被当成有效值，
  于是 url 变成空串，出站消费静默连不上、也不报错；
* 白名单填的是**会话 chat_id**，私聊才是对方 wxid。填错不报错、只是
  什么都采集不到，属于最难查的一类故障。
"""

from __future__ import annotations

from pathlib import Path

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


def test_typing_half_duration_overrides_preserve_other_protections() -> None:
    config = ChannelConfig.from_env(
        {
            "NEXUS_CHANNEL_TYPING_SPEED_CPS": "8.0",
            "NEXUS_CHANNEL_TYPING_MAX_SECONDS": "45",
        }
    )
    original = ChannelConfig.from_env({})
    assert config.typing_speed_cps == 8.0
    assert config.typing_max_seconds == 45.0
    assert config.rhythm == original.rhythm
    assert config.verify_target_chat == original.verify_target_chat is True
    assert config.breaker_failures == original.breaker_failures
    assert config.breaker_cooldown_seconds == original.breaker_cooldown_seconds


def test_typing_defaults_remain_conservative() -> None:
    config = ChannelConfig.from_env({})
    assert config.typing_speed_cps == 4.0
    assert config.typing_max_seconds == 90.0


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


def test_access_policy_config_reads_shared_owner_and_token() -> None:
    config = ChannelConfig.from_env(
        {
            "NEXUS_OWNER_CHANNEL_USER_ID": "wxid_owner",
            "NEXUS_INTERNAL_API_TOKEN": "x" * 32,
            "NEXUS_CHANNEL_ACCESS_POLICY_REFRESH_SECONDS": "15",
            "NEXUS_CHANNEL_ACCESS_POLICY_MAX_STALE_SECONDS": "90",
        }
    )

    assert config.owner_channel_user_id == "wxid_owner"
    assert config.internal_api_token == "x" * 32
    assert config.access_policy_refresh_seconds == 15
    assert config.access_policy_max_stale_seconds == 90


def test_owner_cannot_be_configured_without_internal_token() -> None:
    try:
        ChannelConfig.from_env({"NEXUS_OWNER_CHANNEL_USER_ID": "wxid_owner"})
    except ValueError as exc:
        assert "NEXUS_INTERNAL_API_TOKEN" in str(exc)
    else:  # pragma: no cover - explicit failure is part of the config contract
        raise AssertionError("创造者配置必须要求内部 token")


def test_rhythm_rejects_unknown_level() -> None:
    try:
        ChannelConfig.from_env({"NEXUS_CHANNEL_RHYTHM": "turbo"})
    except ValueError as exc:
        assert "turbo" in str(exc)
    else:  # pragma: no cover - 明确失败比静默降级好
        raise AssertionError("未知节奏档位必须报错")


def test_media_key_auto_refresh_is_opt_in() -> None:
    config = ChannelConfig.from_env({})

    assert config.media_key_auto_refresh is False
    assert config.media_key_sample_file == ""


def test_media_key_auto_refresh_requires_a_fixed_absolute_sample(tmp_path: Path) -> None:
    sample = str(tmp_path / "approved.dat")
    env = {
        "NEXUS_VISION_ENABLED": "true",
        "NEXUS_INTERNAL_API_TOKEN": "x" * 32,
        "NEXUS_CHANNEL_MEDIA_KEY_FILE": r"C:\keys\media.dpapi",
        "NEXUS_CHANNEL_MEDIA_KEY_AUTO_REFRESH": "true",
        "NEXUS_CHANNEL_MEDIA_KEY_SAMPLE_FILE": sample,
    }

    config = ChannelConfig.from_env(env)

    assert config.media_key_auto_refresh is True
    assert config.media_key_sample_file == sample

    try:
        ChannelConfig.from_env({**env, "NEXUS_CHANNEL_MEDIA_KEY_SAMPLE_FILE": "relative.dat"})
    except ValueError as exc:
        assert "绝对路径" in str(exc)
    else:  # pragma: no cover - an auto-refresh sample must be explicit and stable
        raise AssertionError("自动刷新必须要求绝对样本路径")
