"""identity 模块应用层的 Port。

实现位于 infrastructure；应用层只依赖 Protocol，不依赖 SQLAlchemy。
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from nexus.modules.identity.domain.identity import ChannelIdentity


class ChannelIdentityRepository(Protocol):
    """渠道身份的登记簿。"""

    async def ensure(
        self,
        *,
        identity_id: str,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        display_name: str | None,
        seen_at: datetime,
    ) -> None:
        """登记（或刷新）一条渠道身份。**必须幂等**。

        同一坐标重复登记只更新 ``last_seen_at`` 与显示名，绝不新建行——
        唯一约束是最后一道防线，但让它频繁被触发说明调用方逻辑错了。
        """
        ...

    async def get(self, identity_id: str) -> ChannelIdentity | None: ...
