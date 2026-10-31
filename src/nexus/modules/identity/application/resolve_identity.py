"""把渠道坐标解析成内部身份 ID。

这是所有「关于某人的事实」的前置条件：``fact_records.subject_identity_id``
外键指向 ``channel_identities``，不先登记身份就写不进去。

**幂等**：同一坐标重复调用得到同一个 ID，且只在第一次真正建行。
调用方可以放心地在每条消息上调用，不需要判重。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from nexus.modules.identity.application.ports import ChannelIdentityRepository
from nexus.modules.identity.domain.identity import derive_identity_id


@dataclass(frozen=True, kw_only=True)
class ResolveIdentityCommand:
    tenant_id: str
    channel_type: str
    channel_instance_id: str
    channel_user_id: str
    seen_at: datetime
    display_name: str | None = None


class ResolveIdentity:
    """无状态用例：坐标 → identity_id，顺手刷新最后活跃时间。"""

    def __init__(self, repository: ChannelIdentityRepository) -> None:
        self._repository = repository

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
        """返回内部身份 ID。签名刻意与知识模块的 ``IdentityResolver`` 结构一致，
        组合根可以直接注入本对象，不需要额外适配器。
        """
        identity_id = derive_identity_id(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            channel_user_id=channel_user_id,
        )
        # 以库里实际存在的 ID 为准：冲突时派生值可能和既有行不同，
        # 拿派生值返回会让下游外键指向不存在的行。
        return await self._repository.ensure(
            identity_id=identity_id,
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
            channel_user_id=channel_user_id,
            display_name=display_name,
            seen_at=seen_at,
        )

    async def handle(self, command: ResolveIdentityCommand) -> str:
        return await self.resolve(
            tenant_id=command.tenant_id,
            channel_type=command.channel_type,
            channel_instance_id=command.channel_instance_id,
            channel_user_id=command.channel_user_id,
            seen_at=command.seen_at,
            display_name=command.display_name,
        )
