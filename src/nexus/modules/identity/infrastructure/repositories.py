"""identity 模块的仓储实现（PostgreSQL）。"""

from __future__ import annotations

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
    ) -> None:
        """UPSERT。冲突时只刷新「最后活跃」与显示名。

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
        )
        async with self._session_factory() as session:
            await session.execute(stmt)
            await session.commit()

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
