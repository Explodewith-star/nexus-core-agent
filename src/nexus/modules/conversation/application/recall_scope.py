"""跨会话检索的触发与范围判定（C1–C3）。

**为什么是个纯函数模块**：这条判定决定了"要不要去别的会话翻记忆"。它必须
可单测、可回放、可灰度对比——埋进 SQL 或者埋进 prompt 里都做不到，而它的
误判代价很高（把一个 A 群的私事搬进 B 群）。所以：只吃文本与一个布尔量，
不读时钟、不查库。

**为什么默认只在私聊放开**：群里每多说一句别处的内容，都是把第三方的私事
摊开给一屋子人看（R1 红线）。群聊永远停在 ``CURRENT_ONLY``。
"""

from __future__ import annotations

from enum import StrEnum


class RecallScope(StrEnum):
    """这一轮允许看多远。"""

    CURRENT_ONLY = "current_only"
    """只看当前会话（默认，也是群聊唯一允许的取值）。"""

    SAME_PERSON = "same_person"
    """可以看**这个人自己**在别的会话说过的话/经历过的事。"""

    AGENT_WORLD = "agent_world"
    """可以看"她认识的人"这一层聚合（只出摘要，不出别人原文流水）。"""


#: 问"人"的问句。命中 → 需要熟人册。
_PEOPLE_HINTS = (
    "新朋友",
    "认识",
    "见过",
    "新来的",
    "谁啊",
    "是谁",
    "哪个朋友",
    "朋友",
    "这个人",
    "那个人",
)

#: 问"别处发生过什么"的问句。命中 → 需要跨会话召回。
_RECALL_HINTS = (
    "上次",
    "上回",
    "前几",
    "之前说",
    "之前聊",
    "你说过",
    "我说过",
    "那个群",
    "别的群",
    "群里",
    "还记得",
    "记不记得",
    "提过",
)

#: 出现这些词时，即便是"回忆"问句也不能升级范围：它们在问**这一轮**。
_SELF_CONTAINED = ("这条", "这句", "刚刚", "刚才", "现在")

#: 第一人称复数 = 问"你和我之间"的事。这类问题问的是**她们自己的共同经历**，
#: 答案在本次会话的历史里；把"最近认识的人"名录塞进去只会让她把第三人
#: 的相识场合说成"我们俩"的（2026-11-16 C4 评估实测，连着两条都对错了人）。
_OUR_HISTORY = ("我们", "咱俩", "咱们", "我和你", "你和我")


def scope_for(text: str | None, *, direct: bool) -> RecallScope:
    """判断这一轮该看多远。

    顺序：**私聊** → 问人（AGENT_WORLD） → 问回忆（SAME_PERSON） → 当前会话。

    ``_SELF_CONTAINED`` 优先于回忆线索："刚才群里说的"问的是刚刚那条消息，
    不该把别的群翻出来——这是最容易被关键词带偏的一种。
    """
    body = (text or "").strip()
    if not body or not direct:
        return RecallScope.CURRENT_ONLY
    if any(item in body for item in _SELF_CONTAINED):
        return RecallScope.CURRENT_ONLY
    if any(item in body for item in _OUR_HISTORY):
        return RecallScope.CURRENT_ONLY
    if any(item in body for item in _PEOPLE_HINTS):
        return RecallScope.AGENT_WORLD
    if any(item in body for item in _RECALL_HINTS):
        return RecallScope.SAME_PERSON
    return RecallScope.CURRENT_ONLY


def allows_cross_conversation(scope: RecallScope) -> bool:
    return scope is not RecallScope.CURRENT_ONLY
