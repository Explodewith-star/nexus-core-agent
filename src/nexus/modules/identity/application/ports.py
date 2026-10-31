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
    ) -> str:
        """登记（或刷新）一条渠道身份，返回**库里实际存在的** identity_id。

        **必须幂等**：同一坐标重复登记只更新 ``last_seen_at`` 与显示名，
        绝不新建行——唯一约束是最后一道防线，但让它频繁被触发说明调用方逻辑错了。

        **返回库里那行的 ID，而不是传进来的 ID**：唯一约束冲突时
        ``DO UPDATE`` 不会改写主键，若这次派生值与既有行不同，返回派生值会让
        调用方拿着"库里不存在"的 ID 去写外键（实测踩到，症状是
        ``fact_records`` 外键失败）。宁可让老行赢，也不分叉出第二个身份。
        """
        ...

    async def get(self, identity_id: str) -> ChannelIdentity | None: ...
