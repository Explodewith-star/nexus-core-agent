"""消息一落库就记下「谁叫什么」。

**为什么在接收侧而不是「回复之后」**：认人原先挂在回复流程的观察步骤上，
于是只有"她回过的消息"才能学到称呼——而今天 1602 条消息里她只回了 106 条，
而且那条真正的介绍（「这是萝莉，你可以叫他少萝」）刚好赶上生成失败，
整条记忆连同别名一起被跳过。认人这件事**不依赖她回不回话**，也不该依赖
模型调用成败。

这一层只做确定性的事：不调模型、不猜关系、不把名字挂到没 @ 的人头上。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

import structlog

from nexus.modules.conversation.application.ports import PersonAliasStore
from nexus.modules.conversation.domain.alias import (
    equivalent_pairs,
    introduced_aliases,
    self_aliases,
)

LOGGER = structlog.get_logger(__name__)

#: 称呼长度上限。与 ``person_aliases.ck_alias_length`` 一致；
#: 超过的显示名只留在 ``channel_identities.display_name``（Prompt 用得到），
#: 不进别名表——截断一个长昵称会造出一个没人用过的假称呼。
_MAX_ALIAS = 12

#: 缓存上限。只在进程内去重"同一个人的同一个称呼反复写"，不是真相来源。
_CACHE_LIMIT = 4096


class IdentityNamer(Protocol):
    """把渠道坐标登记成内部身份，并顺手刷新显示名。"""

    async def resolve(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        display_name: str | None = None,
    ) -> str: ...


@dataclass(frozen=True, kw_only=True)
class NamingObservation:
    tenant_id: str
    channel_type: str
    channel_instance_id: str
    message_id: str
    sender_channel_user_id: str
    occurred_at: datetime
    text: str = ""
    mention_channel_user_ids: Sequence[str] = ()
    display_name: str | None = None
    group: bool = False


class SpeakerNaming:
    """从每条入站消息里记下"谁叫什么"。

    ``identities`` 负责 ``channel_identities.display_name``（Prompt 渲染、
    "最近认识谁"、``who_is`` 的兜底都读它）；
    ``aliases`` 负责"称呼 → wxid"（``who_is`` 的主路径）。
    两个都能缺省：缺省时对应那一步直接跳过，不影响收消息。
    """

    def __init__(
        self,
        *,
        aliases: PersonAliasStore | None = None,
        identities: IdentityNamer | None = None,
        agent_channel_user_id: str = "",
    ) -> None:
        self._aliases = aliases
        self._identities = identities
        self._agent = agent_channel_user_id
        self._bound: set[tuple[str, str, str]] = set()

    async def observe(self, observation: NamingObservation) -> None:
        """失败只留 warning：叫不出名字比丢一条消息轻得多。"""
        if observation.display_name:
            await self._remember_display_name(observation)
        if self._aliases is None:
            return
        text = observation.text
        sender = observation.sender_channel_user_id
        if sender and sender != self._agent:
            display_name = (observation.display_name or "").strip()
            candidates = list(self_aliases(text, known_names=(display_name,)))
            if display_name and len(display_name) <= _MAX_ALIAS:
                candidates.append(display_name)
            await self._bind(observation, candidates, sender)
        introduced = introduced_aliases(text)
        if introduced:
            targets = [
                item
                for item in observation.mention_channel_user_ids
                if item and item != self._agent
            ]
            # 一句里 @ 了两个人时无法确定"这是在介绍谁"，宁可不记。
            if len(dict.fromkeys(targets)) == 1:
                await self._bind(observation, introduced, targets[0])
        if not observation.group:
            for left, right in equivalent_pairs(text):
                await self._bind_pair(observation, left, right)

    async def _remember_display_name(self, observation: NamingObservation) -> None:
        if self._identities is None:
            return
        try:
            await self._identities.resolve(
                tenant_id=observation.tenant_id,
                channel_type=observation.channel_type,
                channel_instance_id=observation.channel_instance_id,
                channel_user_id=observation.sender_channel_user_id,
                seen_at=observation.occurred_at,
                display_name=observation.display_name,
            )
        except Exception as exc:  # 身份登记失败不该影响收消息
            LOGGER.warning(
                "naming.identity_failed",
                message_id=observation.message_id,
                error_type=type(exc).__name__,
            )

    async def _bind(
        self,
        observation: NamingObservation,
        aliases: Sequence[str],
        channel_user_id: str,
    ) -> None:
        if self._aliases is None or not aliases or not channel_user_id:
            return
        pending = [
            alias
            for alias in dict.fromkeys(aliases)
            if alias
            and (
                observation.channel_instance_id,
                channel_user_id,
                alias,
            )
            not in self._bound
        ]
        if not pending:
            return
        try:
            await self._aliases.bind(
                tenant_id=observation.tenant_id,
                channel_instance_id=observation.channel_instance_id,
                aliases=pending,
                channel_user_id=channel_user_id,
                source_message_id=observation.message_id,
                at=observation.occurred_at,
            )
        except Exception as exc:
            LOGGER.warning(
                "naming.bind_failed",
                message_id=observation.message_id,
                error_type=type(exc).__name__,
            )
            return
        if len(self._bound) < _CACHE_LIMIT:
            self._bound.update(
                (observation.channel_instance_id, channel_user_id, alias) for alias in pending
            )

    async def _bind_pair(self, observation: NamingObservation, left: str, right: str) -> None:
        if self._aliases is None:
            return
        try:
            left_ids = await self._aliases.resolve(
                tenant_id=observation.tenant_id,
                channel_instance_id=observation.channel_instance_id,
                alias=left,
            )
            right_ids = await self._aliases.resolve(
                tenant_id=observation.tenant_id,
                channel_instance_id=observation.channel_instance_id,
                alias=right,
            )
        except Exception as exc:
            LOGGER.warning(
                "naming.resolve_failed",
                message_id=observation.message_id,
                error_type=type(exc).__name__,
            )
            return
        targets = tuple(dict.fromkeys((*left_ids, *right_ids)))
        if len(targets) == 1:
            await self._bind(observation, (left, right), targets[0])


__all__ = ["IdentityNamer", "NamingObservation", "SpeakerNaming"]
