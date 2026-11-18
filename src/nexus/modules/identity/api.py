"""identity 模块的唯一对外出口。

其他模块只能 import 本模块，不得直接引用 domain / application / infrastructure。

知识模块需要把「渠道坐标 → 内部身份」这一步接进来，但它不该知道本模块的
分层结构，因此这里只导出稳定的派生函数（纯函数，无 IO）与一个组合根用的
构造函数。
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.identity.application.ports import ChannelIdentityRepository
from nexus.modules.identity.application.resolve_identity import (
    ResolveIdentity,
    ResolveIdentityCommand,
)
from nexus.modules.identity.domain.identity import ChannelIdentity, derive_identity_id
from nexus.modules.identity.infrastructure.repositories import (
    SqlChannelDisplayNames,
    SqlChannelIdentityRepository,
)

__all__ = [
    "ChannelIdentity",
    "ChannelIdentityRepository",
    "ResolveIdentity",
    "ResolveIdentityCommand",
    "build_lookup_display_names",
    "build_resolve_identity",
    "derive_identity_id",
]


def build_resolve_identity(
    session_factory: async_sessionmaker[AsyncSession],
) -> ResolveIdentity:
    """组合根用：装配一个可用的身份解析器。"""
    return ResolveIdentity(SqlChannelIdentityRepository(session_factory))


def build_lookup_display_names(
    session_factory: async_sessionmaker[AsyncSession],
) -> SqlChannelDisplayNames:
    """组合根用：批量取渠道显示名（跨会话记忆渲染人要用到）。"""
    return SqlChannelDisplayNames(session_factory)
