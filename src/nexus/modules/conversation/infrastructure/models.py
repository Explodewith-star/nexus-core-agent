"""conversation 模块的持久化模型（纯数据表）。

本文件只放**字段稳定、需要按字段查询**的表。有不变量的聚合
（如 ``Conversation``、``ConversationState``）由领域模型表达，
其可变快照存放在 ``conversations.state`` 的 JSONB 里。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from nexus.shared.infra.db import Base


class InboundEventRow(Base):
    """入站事件原始记录。幂等唯一约束是 I1 的最终防线。"""

    __tablename__ = "inbound_events"

    event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    workspace_id: Mapped[str | None] = mapped_column(Text)
    channel_type: Mapped[str] = mapped_column(Text, nullable=False)
    channel_instance_id: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_id: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[str | None] = mapped_column(Text)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "channel_instance_id",
            "idempotency_key",
            name="uq_inbound_events_idempotency",
        ),
        Index("ix_inbound_events_conversation", "conversation_id", "occurred_at"),
    )


class ConversationRow(Base):
    """会话投影。``state`` 存放 World State 的 JSONB 快照。"""

    __tablename__ = "conversations"

    conversation_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    workspace_id: Mapped[str | None] = mapped_column(Text)
    channel_type: Mapped[str] = mapped_column(Text, nullable=False)
    channel_instance_id: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str | None] = mapped_column(Text)
    message_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    last_sequence: Mapped[int | None] = mapped_column(BigInteger)
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    state: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))

    __table_args__ = (Index("ix_conversations_scope", "tenant_id", "channel_instance_id"),)


class MessageRow(Base):
    """消息投影。

    注意：``(conversation_id, channel_sequence)`` **不是唯一索引**。
    序号重复代表渠道侧的乱序或重复投递，去重职责属于事件幂等键（I1），
    若在此加唯一约束会让重复序号的事件整笔失败，代价高于收益。
    """

    __tablename__ = "messages"

    message_id: Mapped[str] = mapped_column(Text, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.conversation_id", ondelete="CASCADE"), nullable=False
    )
    channel_sequence: Mapped[int | None] = mapped_column(BigInteger)
    sender_channel_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index("ix_messages_conversation_sequence", "conversation_id", "channel_sequence"),
        # 自动回复桥接按 occurred_at 扫"最近未决策的消息"，没有它每轮都是全表扫。
        Index("ix_messages_occurred_at", "occurred_at"),
    )


class AutonomyBudgetRow(Base):
    """自治预算快照。

    必须持久化：否则重启后能量重置，频控与冷却全部失效。
    规则参数一并存储，使历史行为可回答"当时用的是哪套配置"。
    """

    __tablename__ = "autonomy_budgets"

    conversation_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("conversations.conversation_id", ondelete="CASCADE"),
        primary_key=True,
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    energy: Mapped[int] = mapped_column(Integer, nullable=False)
    last_refill_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    max_energy: Mapped[int] = mapped_column(Integer, nullable=False)
    regen_per_minute: Mapped[int] = mapped_column(Integer, nullable=False)
    busy_threshold: Mapped[int] = mapped_column(Integer, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))

    __table_args__ = (
        CheckConstraint("energy >= 0 AND energy <= max_energy", name="ck_autonomy_energy_range"),
        CheckConstraint("regen_per_minute >= 0", name="ck_autonomy_regen_nonneg"),
        CheckConstraint("busy_threshold >= 0", name="ck_autonomy_threshold_nonneg"),
    )


class ChatActionRow(Base):
    """Agent 行为审计流，同时是频控与冷却的数据源。

    ``target_message_id`` **不加外键**：微信通道首次启动只回看固定窗口，
    目标消息可能尚未入库，加外键会导致插入失败。
    """

    __tablename__ = "chat_actions"

    action_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_id: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    target_message_id: Mapped[str | None] = mapped_column(Text)
    #: **机器码**，可 ``GROUP BY``。形如 ``no_signal`` / ``model_suppressed``。
    reason_code: Mapped[str | None] = mapped_column(Text)
    #: 模型自己给出的理由原话（自由文本）。与 ``reason_code`` 分开存，
    #: 因为前者要能聚合、后者要能读，塞进同一个字段会互相污染。
    model_reason: Mapped[str | None] = mapped_column(Text)
    cost_micro_usd: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_chat_actions_conversation_time", "conversation_id", "occurred_at"),
        # 自动回复桥接用 (conversation_id, target_message_id) 反连接判断
        # "这条消息决策过没有"。部分索引：no_reply 之外的 action 也可能没有目标消息。
        Index(
            "ix_chat_actions_target",
            "conversation_id",
            "target_message_id",
            postgresql_where=text("target_message_id IS NOT NULL"),
        ),
        CheckConstraint("cost_micro_usd >= 0", name="ck_chat_actions_cost_nonneg"),
    )


# ------------------------------------------------------------------ 心智状态
#
# 这四张表与 ``fact_records`` **物理隔离**。理由不是洁癖：事实表里的一行是
# "用户说过这件事"，要能拿去做证据核验；而心情、印象、猜测是**她的主观**，
# 一旦混进同一个池子，模型就会开始把"我觉得他可能有点烦我"当成事实复述。


class AgentMoodRow(Base):
    """全局心情快照（单行）。``agent_id`` 用渠道身份，没人时用 ``self``。

    必须持久化：内存里的心情一重启就归零，而"昨天被气到、今天还没缓过来"
    正是让状态显得真实的那部分。
    """

    __tablename__ = "agent_moods"

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    valence: Mapped[float] = mapped_column(Float, nullable=False)
    arousal: Mapped[float] = mapped_column(Float, nullable=False)
    patience: Mapped[float] = mapped_column(Float, nullable=False)
    #: 状态已经演化到哪一刻。下次加载时用它算衰减，**不用 created_at**。
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint("valence >= -1 AND valence <= 1", name="ck_agent_moods_valence"),
        CheckConstraint("arousal >= 0 AND arousal <= 1", name="ck_agent_moods_arousal"),
        CheckConstraint("patience >= 0 AND patience <= 1", name="ck_agent_moods_patience"),
    )


class RelationshipStateRow(Base):
    """她**对某个人的**印象。一人一行，跨会话共享。

    按 ``channel_user_id`` 而不是按会话：同一个人在私聊和群里是同一个朋友，
    分成两份会让"私聊很熟、群里陌生"。
    """

    __tablename__ = "relationship_states"

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    channel_user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    familiarity: Mapped[float] = mapped_column(Float, nullable=False, server_default=text("0"))
    warmth: Mapped[float] = mapped_column(Float, nullable=False, server_default=text("0"))
    interaction_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    last_interaction_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "familiarity >= 0 AND familiarity <= 1", name="ck_relationship_familiarity"
        ),
        CheckConstraint("warmth >= -1 AND warmth <= 1", name="ck_relationship_warmth"),
        CheckConstraint("interaction_count >= 0", name="ck_relationship_count_nonneg"),
    )


class AgentThoughtRow(Base):
    """内心独白。**永远不会被发出去**。

    ``appraisal`` 同时是状态演化的输入：模型在这一次调用里既说了话，
    也报了自己什么感觉。合并成一次调用是刻意的——多一次调用就多一份延迟，
    而"边想边说"本来就该是同一件事的两个产物。
    """

    __tablename__ = "agent_thoughts"

    thought_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_id: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[str | None] = mapped_column(Text)
    thought: Mapped[str] = mapped_column(Text, nullable=False)
    appraisal: Mapped[str] = mapped_column(Text, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_agent_thoughts_conversation_time", "conversation_id", "occurred_at"),
    )


class AgentReflectionRow(Base):
    """反思：她自己琢磨出来的、关于某个人的判断。

    ``scope`` / ``subject_id`` 一起决定"这条是琢磨谁的"。
    本期只写 ``person``，``global`` 留给跨会话聚合。
    """

    __tablename__ = "agent_reflections"

    reflection_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    subject_id: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_id: Mapped[str | None] = mapped_column(Text)
    insight: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, server_default=text("0.5"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        # 注入时要按"这个人 + 最近"取，缺了就是每轮全表扫。
        Index("ix_agent_reflections_subject", "agent_id", "subject_id", "created_at"),
        CheckConstraint(
            "confidence >= 0 AND confidence <= 1", name="ck_agent_reflections_confidence"
        ),
    )
