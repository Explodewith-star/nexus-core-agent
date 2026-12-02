"""记忆查询工具的定义与调用上下文（G2）。

**为什么是工具而不是"把记忆塞进 Prompt"**：注入路线只能放 top-k，模型看不见就等于不存在，
于是她会为圆场而编（2026-11-18 10:04「最近还真没认识谁」→ 10:06「那是我熟人圈的，
不算新认识的」）。工具路线下，模型先查、拿到 `{"found": false}` 才知道"确实没有"。

**这个文件只放纯数据与 Protocol**：``ToolSpec`` 是 JSON Schema，不含实现；
执行器由组合根注入 ``MemoryToolRunner`` 的实现（infrastructure），
所以``application`` 层不知道任何表名。

**三个硬边界（写进每个工具的描述，也是实现契约）**：

1. 参数只有 ``str | int | 枚举`` —— 没有 SQL、没有路径、没有自由 JSON；
2. 可见性在**返回值构造**里定，不靠 Prompt 约束：群聊里 ``who_is`` 根本不返回
   "他在别处说过什么"，越权在物理上不可能；
3. 分寸（D2）仍然唯一决定"能不能说"：工具只返回 ``visible()`` 放行的条目。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from nexus.shared.application.llm import ToolSpec


@dataclass(frozen=True, slots=True)
class ToolContext:
    """一次回复里工具调用的上下文。

    这些字段决定**能查到什么范围**——注意 ``direct``：群聊与私聊的可见范围不同，
    而这个区别必须由执行器读取，不能靠模型自觉。
    """

    tenant_id: str
    channel_instance_id: str
    conversation_id: str
    asker_channel_user_id: str
    direct: bool
    now: datetime
    agent_id: str = ""
    subject_channel_user_id: str = ""
    subject_display_name: str = ""


class MemoryToolRunner(Protocol):
    """工具执行器。

    ``run`` 必须**不抛异常**：任何失败都返回一段给模型看的说明文字
    （"查询失败"也算信息，比静默返回空串好——空串会被模型当成"确实没有"）。
    """

    async def run(self, name: str, ctx: ToolContext, arguments: str) -> str: ...


def group_relationship_query(question: str, ctx: ToolContext) -> dict[str, str] | None:
    if ctx.direct:
        return None
    target = re.search(
        r"你(?:和|跟|对)\s*(.{1,40}?)\s*(?:的)?(?:关系(?:怎么样|如何)|熟吗|聊得来吗|怎么样)",
        question,
    )
    if target and not any(term in target[1] for term in ("谁", "哪些", "哪几")):
        return {"mode": "person", "subject": target[1].strip()}
    if ctx.subject_channel_user_id and any(
        term in question for term in ("你跟", "你和", "关系怎么样", "熟吗", "聊得来")
    ):
        return {"mode": "person"}
    if any(term in question for term in ("聊得来", "最亲近", "关系最好", "好感度", "关系比较好")):
        return {"mode": "affinity"}
    if any(
        term in question
        for term in ("比较熟", "最熟", "跟谁熟", "和谁熟", "跟哪些人熟", "和哪些人熟")
    ):
        return {"mode": "familiar"}
    if any(
        term in question for term in ("认识谁", "认识哪些", "认识哪几", "认识的人", "还有谁你认识")
    ):
        return {"mode": "known"}
    return None


# ── 工具定义（纯数据） ───────────────────────────────────────────────────────
#
# 描述写法有讲究：**写给模型看的是"什么时候该调"**，不是"这个函数做了什么"。
# 项目已有教训：给模型的选项要写成约束（「可以用 parts」只触发 1/100）。

_PERSON_NAME = {
    "type": "string",
    "description": "对方的称呼（昵称/外号/备注名），原样给，不用自己改写",
}


MEMORY_TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="recent_acquaintances",
        description=(
            "查询你最近认识的人。当被问到「最近认识了哪些人」「认识谁」"
            "「有没有新朋友」时必须调用，不要凭印象回答。\n"
            "群里只返回本群比较熟的几个人。has_more=true 时自然补一句还有其他人，"
            "不要说只有这些人，也别报总数或要求翻页。私聊可以回忆第一次在哪见过。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "往回想多少天，默认 30",
                    "minimum": 1,
                    "maximum": 365,
                },
                "mode": {
                    "type": "string",
                    "enum": ["known", "familiar", "affinity", "person"],
                },
                "subject": _PERSON_NAME,
            },
        },
    ),
    ToolSpec(
        name="who_is",
        description=(
            "查询某个称呼指的是谁。当被问到「X 是谁」「你认识 X 吗」"
            "「X 什么时候认识的」时必须调用——**包括你觉得不认识的称呼**，"
            "先查再说不知道。\n"
            "返回：这个人叫什么、有哪些称呼、在哪见过、什么时候第一次见、"
            "以及可以公开的画像摘要。查不到会明确告诉你 found=false。"
        ),
        parameters={
            "type": "object",
            "properties": {"alias": _PERSON_NAME},
            "required": ["alias"],
        },
    ),
    ToolSpec(
        name="recall_quote",
        description=(
            "取回你背下来的一段原文。当对方要你「背一下」「念一遍」"
            "「原话是什么」「那段还记得吗」，或者提到某段语录/诗/歌词时调用。\n"
            "返回 body 时**必须逐字全文输出**，不要改写、不要只念开头、"
            "不要加自己的解释。返回 found=false 表示你真的没有这段，"
            "这时只能老实说记不清，**绝对不许自己编一段**。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": "那段内容的名字或开头几个字（原话里出现的就行）",
                }
            },
            "required": ["topic"],
        },
    ),
    ToolSpec(
        name="person_facts",
        description=(
            "查询关于**当前这个人**已知的事实。被问到「我什么段位」"
            "「我喜欢什么」「我玩什么」时调用。\n"
            "按领域分组返回（游戏/口味/宠物/生活/计划）。"
            "**没写到的就是不知道**，不要把一个领域的答案安到另一个领域上。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "domain": {
                    "type": "string",
                    "enum": ["game", "food", "pet", "life", "plan", "all"],
                    "description": "限定领域；不确定就传 all",
                }
            },
        },
    ),
    ToolSpec(
        name="pending_commitments",
        description=(
            "查询还没完成的约定。被问到「你还记得答应我什么吗」"
            "「昨天让你提醒我的事」时调用。\n"
            "注意返回内容已经按场合裁剪过：在这个场合不该说的细节不会给你。"
        ),
        parameters={"type": "object", "properties": {}},
    ),
    ToolSpec(
        name="search_conversations",
        description=(
            "在你们聊过的内容里做语义检索。被问到「我们之前说过的那个」"
            "「上次提到的」时调用。\n"
            "只返回**当前这个人自己说过的话**，不会返回别人在别处说的话。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要找什么，用几个关键词"},
                "limit": {
                    "type": "integer",
                    "description": "最多几条，默认 5",
                    "minimum": 1,
                    "maximum": 10,
                },
            },
            "required": ["query"],
        },
    ),
    ToolSpec(
        name="sticker_history",
        description=(
            "查你自己收藏的表情包：什么时候收的、为什么收、用过几次。"
            "被问到「这张表情你什么时候收的」「你怎么会有这张」「你收藏了几个表情」时"
            "**必须调用**，不要凭印象回答。\n"
            "不给 md5 时返回最近收藏的几张；给了 md5（或它的前 8 位）就返回那一张。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "md5": {
                    "type": "string",
                    "description": "表情编号（前 8 位就够），不给自己最近收藏的几张",
                }
            },
        },
    ),
)


TOOL_SPECS_BY_NAME: Mapping[str, ToolSpec] = {spec.name: spec for spec in MEMORY_TOOL_SPECS}


def parse_arguments(raw: str) -> dict[str, Any]:
    """把模型给的参数当**不可信输入**解析。

    任何解析失败都退化成空参，而不是抛异常——工具参数错不该让整条回复失败。
    执行器只认自己声明过的键，多余键一律忽略。
    """
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}
