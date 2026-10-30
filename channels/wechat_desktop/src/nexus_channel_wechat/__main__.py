"""入口：``python -m nexus_channel_wechat``。

环境变量见 README。当前阶段默认 **dry 发送 + 只读**。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from nexus_channel_wechat.agent import ChannelAgent
from nexus_channel_wechat.config import ChannelConfig
from nexus_channel_wechat.mapper import to_canonical_event
from nexus_channel_wechat.messages import MessageSource
from nexus_channel_wechat.sender import build_sender
from nexus_channel_wechat.sink import EventSink, HttpSink, StdoutSink
from nexus_channel_wechat.source import FixtureSource, WechatDbSource


def _build_source(config: ChannelConfig) -> MessageSource:
    kind = os.environ.get("NEXUS_CHANNEL_SOURCE", "wechat")
    if kind == "fixture":
        path = os.environ.get("NEXUS_CHANNEL_FIXTURE_PATH", "")
        if not path:
            raise SystemExit("fixture 模式需要 NEXUS_CHANNEL_FIXTURE_PATH")
        return FixtureSource(Path(path))

    return WechatDbSource.open(
        config.wechatauto_path,
        self_wxid=config.self_wxid,
        whitelist=config.whitelist,
        startup_backlog_seconds=config.startup_backlog_seconds,
    )


def _build_sink(config: ChannelConfig) -> EventSink:
    if os.environ.get("NEXUS_CHANNEL_SINK", "http") == "stdout":
        return StdoutSink()
    return HttpSink(config.platform_url)


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("NEXUS_CHANNEL_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
    )

    config = ChannelConfig.from_env()
    sender = build_sender(config.send_backend)
    source = _build_source(config)
    sink = _build_sink(config)

    logging.getLogger("nexus.channel.wechat").info(
        "配置：instance=%s backend=%s platform=%s",
        config.channel_instance_id,
        config.send_backend,
        config.platform_url,
    )

    agent = ChannelAgent(
        source=source,
        mapper=lambda raw: to_canonical_event(raw, config=config),
        sink=sink,
        poll_interval_seconds=config.poll_interval_seconds,
    )
    # 出站发送在 P3-2 接入；现在仅确认后端可用
    _ = sender

    if os.environ.get("NEXUS_CHANNEL_ONCE", "") in {"1", "true", "yes"}:
        accepted = agent.run_once()
        logging.getLogger("nexus.channel.wechat").info("单轮完成，接受 %d 条", accepted)
        return 0

    agent.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
