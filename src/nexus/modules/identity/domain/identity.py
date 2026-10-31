"""渠道身份与内部身份的对应关系。

设计要点：**内部身份 ID 由渠道坐标确定性派生，不是自增也不是随机 UUID**。

理由：

* 同一条入站消息可能被多个 worker（回复桥接、记忆抽取）同时看到，派生值
  保证它们算出同一个身份，不需要「先查库再插入」的竞态处理；
* 重启、重建库、换机器之后 ID 依然可复现，历史事实不会指向一个消失的身份；
* 派生键与 ``channel_identities`` 的唯一约束完全一致
  （``tenant_id + channel_instance_id + channel_user_id``），两边不会分叉。

``person`` 是跨渠道合并后的自然人，本版本不建：一个人在同一渠道的多个账号
是否属于同一个人，需要人工确认，属于后续能力。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from nexus.shared.domain.base import ValueObject
from nexus.shared.domain.errors import InvalidValueError

#: 身份 ID 的命名空间。**一旦上线就不能改**——改了会让所有历史 identity_id
#: 变成孤儿，已有事实、候选、向量全部指向不存在的身份。
_IDENTITY_NAMESPACE = uuid.UUID("1f2b6a3c-7d94-5e08-a6b1-3c9d2e7f4a58")


def derive_identity_id(
    *,
    tenant_id: str,
    channel_instance_id: str,
    channel_user_id: str,
) -> str:
    """从渠道坐标派生稳定的内部身份 ID。

    用 ``\\x00`` 作分隔符：渠道 ID 里不会出现 NUL，避免
    ``("a", "bc")`` 与 ``("ab", "c")`` 拼出同一个键。
    """
    for name, value in (
        ("tenant_id", tenant_id),
        ("channel_instance_id", channel_instance_id),
        ("channel_user_id", channel_user_id),
    ):
        if not value:
            raise InvalidValueError(f"{name} 不能为空（身份派生需要完整坐标）")
    key = f"{tenant_id}\x00{channel_instance_id}\x00{channel_user_id}"
    return f"idn_{uuid.uuid5(_IDENTITY_NAMESPACE, key).hex}"


@dataclass(frozen=True, kw_only=True)
class ChannelIdentity(ValueObject):
    """一个渠道账号在平台内的投影。"""

    identity_id: str
    tenant_id: str
    channel_type: str
    channel_instance_id: str
    channel_user_id: str
    display_name: str | None = None
    person_id: str | None = None
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None

    def __post_init__(self) -> None:
        if not self.identity_id:
            raise InvalidValueError("identity_id 不能为空")
        if not self.channel_user_id:
            raise InvalidValueError("channel_user_id 不能为空")
