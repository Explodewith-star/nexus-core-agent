"""identity 模块的仓储实现（PostgreSQL）。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.identity.domain.identity import ChannelIdentity
from nexus.modules.identity.infrastructure.models import ChannelIdentityRow


class SqlChannelIdentityRepository:
    """身份登记簿。

    自己管理 session：它被后台 worker 与用例层直接调用，不参与别的事务边界。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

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
        """UPSERT，返回**库里实际存在的那个** identity_id。

        为什么返回而不是直接忽略：``(tenant, instance, channel_user)`` 上有唯一
        约束，冲突时 ``DO UPDATE`` 不会改写主键。若这次派生出的 ID 与既有行不同
        （命名空间常量变过、或该坐标由别的路径登记过），返回值必须是既有行的 ID——
        否则调用方拿着一个"库里不存在"的 ID 去写 ``fact_records``，直接外键失败。
        宁可让老行赢，也不要分叉出第二个身份。

        **不覆盖 first_seen_at**：那是身份第一次出现的证据，重新登记时改写
        等于抹掉历史。显示名只在有新值时才更新——事件里没带显示名时不该把
        已知的名字清空。
        """
        values: dict[str, object] = {
            "identity_id": identity_id,
            "tenant_id": tenant_id,
            "channel_type": channel_type,
            "channel_instance_id": channel_instance_id,
            "channel_user_id": channel_user_id,
            "display_name": display_name,
            "first_seen_at": seen_at,
            "last_seen_at": seen_at,
        }
        update_set: dict[str, object] = {"last_seen_at": seen_at}
        if display_name:
            update_set["display_name"] = display_name

        stmt = (
            pg_insert(ChannelIdentityRow)
            .values(**values)
            .on_conflict_do_update(
                constraint="uq_channel_identities_external",
                set_=update_set,
            )
            .returning(ChannelIdentityRow.identity_id)
        )
        async with self._session_factory() as session:
            stored = (await session.execute(stmt)).scalar_one()
            await session.commit()
        return str(stored)

    async def get(self, identity_id: str) -> ChannelIdentity | None:
        stmt = select(
            ChannelIdentityRow.identity_id,
            ChannelIdentityRow.tenant_id,
            ChannelIdentityRow.channel_type,
            ChannelIdentityRow.channel_instance_id,
            ChannelIdentityRow.channel_user_id,
            ChannelIdentityRow.display_name,
            ChannelIdentityRow.person_id,
            ChannelIdentityRow.first_seen_at,
            ChannelIdentityRow.last_seen_at,
        ).where(ChannelIdentityRow.identity_id == identity_id)
        async with self._session_factory() as session:
            row = (await session.execute(stmt)).first()
        if row is None:
            return None
        return ChannelIdentity(
            identity_id=row.identity_id,
            tenant_id=row.tenant_id,
            channel_type=row.channel_type,
            channel_instance_id=row.channel_instance_id,
            channel_user_id=row.channel_user_id,
            display_name=row.display_name,
            person_id=row.person_id,
            first_seen_at=row.first_seen_at,
            last_seen_at=row.last_seen_at,
        )


class SqlChannelDisplayNames:
    """按渠道坐标批量取显示名（跨会话记忆渲染用）。

    **为什么单独一个查询**：C1「最近认识谁」一次要渲染 10 个人，逐个人去查
    ``channel_identities`` 就是 10 次往返；这里一条 ``IN`` 拿全。

    **为什么在 identity 模块**：显示名属于身份，会话模块读它就是跨模块
    读别人的表。组合根把它当可调用对象注入会话模块，边界保持不变。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def names(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        channel_user_ids: Sequence[str],
    ) -> dict[str, str]:
        wanted = [item for item in dict.fromkeys(channel_user_ids) if item]
        if not wanted:
            return {}
        stmt = select(ChannelIdentityRow.channel_user_id, ChannelIdentityRow.display_name).where(
            ChannelIdentityRow.tenant_id == tenant_id,
            ChannelIdentityRow.channel_instance_id == channel_instance_id,
            ChannelIdentityRow.channel_user_id.in_(wanted),
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()
        return {str(row.channel_user_id): str(row.display_name) for row in rows if row.display_name}
