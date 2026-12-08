"""conversation 模块的持久化模型（纯数据表）。

本文件只放**字段稳定、需要按字段查询**的表。有不变量的聚合
（如 ``Conversation``、``ConversationState``）由领域模型表达，
其可变快照存放在 ``conversations.state`` 的 JSONB 里。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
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
    #: 人看得懂的名字（群名/备注）。``title`` 是渠道每次报上来的原始值，
    #: 首次创建时常常就是 ``xxx@chatroom``；这一列只在拿到**真名字**时才写。
    #: 没有它，"在哪里认识的"这类回忆根本渲染不出来。
    display_name: Mapped[str | None] = mapped_column(Text)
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
    memory_learning_blocked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )

    __table_args__ = (
        Index("ix_messages_conversation_sequence", "conversation_id", "channel_sequence"),
        # 自动回复桥接按 occurred_at 扫"最近未决策的消息"，没有它每轮都是全表扫。
        Index("ix_messages_occurred_at", "occurred_at"),
        # 跨会话记忆（C1–C4）：按"这个人"跨会话取他自己说过的话。
        # 没有它，一条"上次你说…"的召回就是全表扫。
        Index("ix_messages_sender_time", "sender_channel_user_id", "occurred_at"),
    )


class GroupLearningChoiceRow(Base):
    __tablename__ = "group_memory_learning_choices"

    message_id: Mapped[str] = mapped_column(Text, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.conversation_id", ondelete="CASCADE"), nullable=False
    )
    channel_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    allowed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    channel_sequence: Mapped[int | None] = mapped_column(BigInteger)

    __table_args__ = (
        Index(
            "ix_group_memory_learning_choices_sender",
            "conversation_id",
            "channel_user_id",
            "occurred_at",
            "channel_sequence",
            "message_id",
        ),
    )


class PersonEncounterRow(Base):
    """她和某个人的**接触时间线**：谁、什么时候第一次见、在哪个会话、怎么认识的。

    **为什么单独成表，不现算**：``first_seen_at`` 必须是稳定值。从 ``messages``
    现算会被遗忘/回采影响（消息删掉，"第一次见"就漂移），而且消息表一年后就是
    几十万行、每次问"最近认识谁"都全表扫。这张表是 C1 的**唯一事实来源**，
    增量维护成本只有一次 upsert。
    """

    __tablename__ = "person_encounters"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    channel_instance_id: Mapped[str] = mapped_column(Text, primary_key=True)
    subject_channel_user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("conversations.conversation_id", ondelete="CASCADE"),
        primary_key=True,
    )
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    message_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    first_message_id: Mapped[str] = mapped_column(Text, nullable=False)
    #: 第一次见面时他说的那句话（≤200 字），回答"怎么认识的"用。
    first_quote: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    #: ``self_intro`` 自报家门 / ``introduced_by`` 被别人介绍 / ``appeared`` 就是出现了
    intro_kind: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'appeared'"))

    __table_args__ = (
        CheckConstraint("message_count > 0", name="ck_encounter_count_positive"),
        CheckConstraint("first_seen_at <= last_seen_at", name="ck_encounter_clock_order"),
        CheckConstraint(
            "intro_kind IN ('self_intro', 'introduced_by', 'appeared')",
            name="ck_encounter_intro_kind",
        ),
        Index("ix_encounters_recent", "tenant_id", "first_seen_at"),
        Index(
            "ix_encounters_person",
            "tenant_id",
            "channel_instance_id",
            "subject_channel_user_id",
        ),
    )


class AgentKnowledgeRow(Base):
    """她自己学到的东西（D1）：教给她的语录、设定、约定。

    独立于 ``fact_records``（那人是什么样）与 ``episode_records``（那次聊了什么），
    因为"背下一段话"既不受 13 个闭集谓词约束，也不该被"同谓词只留一条 ACTIVE"合并。
    """

    __tablename__ = "agent_knowledge"

    knowledge_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_instance_id: Mapped[str] = mapped_column(Text, nullable=False)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    topic: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    sensitivity: Mapped[str] = mapped_column(Text, nullable=False)
    sensitivity_source: Mapped[str] = mapped_column(Text, nullable=False)
    lock_state: Mapped[str] = mapped_column(Text, nullable=False)
    consent: Mapped[str] = mapped_column(Text, nullable=False)
    taught_by: Mapped[str] = mapped_column(Text, nullable=False)
    source_message_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_conversation_id: Mapped[str] = mapped_column(Text, nullable=False)
    instruction_message_id: Mapped[str | None] = mapped_column(Text)
    audience_grants: Mapped[dict[str, dict[str, str | None]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    #: 自引用且 DEFERRABLE：supersede 与插入要在同一事务里完成。
    superseded_by_id: Mapped[str | None] = mapped_column(
        Text,
        ForeignKey(
            "agent_knowledge.knowledge_id",
            ondelete="SET NULL",
            deferrable=True,
            initially="DEFERRED",
        ),
    )
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("length(body) BETWEEN 1 AND 4000", name="ck_knowledge_body_length"),
        CheckConstraint(
            "kind IN ('quote', 'setting', 'rule', 'promise', 'definition', 'fact')",
            name="ck_knowledge_kind",
        ),
        CheckConstraint(
            "sensitivity IN ('public', 'internal', 'private', 'secret')",
            name="ck_knowledge_sensitivity",
        ),
        CheckConstraint(
            "sensitivity_source IN ('rule', 'model', 'user')",
            name="ck_knowledge_sensitivity_source",
        ),
        CheckConstraint(
            "lock_state IN ('open', 'confirm', 'locked')", name="ck_knowledge_lock_state"
        ),
        CheckConstraint("consent IN ('granted', 'pending', 'denied')", name="ck_knowledge_consent"),
        CheckConstraint("version >= 1", name="ck_knowledge_version_positive"),
        CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from", name="ck_knowledge_valid_interval"
        ),
        Index(
            "uq_agent_knowledge_active",
            "tenant_id",
            "channel_instance_id",
            "agent_id",
            "topic",
            unique=True,
            postgresql_where=text("valid_to IS NULL"),
        ),
        Index(
            "ix_agent_knowledge_taught_by",
            "tenant_id",
            "taught_by",
            postgresql_where=text("valid_to IS NULL"),
        ),
        Index("ix_agent_knowledge_source", "source_message_id"),
    )


class PendingTeachingRow(Base):
    __tablename__ = "agent_teaching_pending"
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    channel_instance_id: Mapped[str] = mapped_column(Text, primary_key=True)
    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(Text, primary_key=True)
    taught_by: Mapped[str] = mapped_column(Text, primary_key=True)
    message_id: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PersonAliasRow(Base):
    """她听到过的一个称呼，以及它指向谁（G4）。

    真机证据（2026-11-18）：群里说「这位就是松洋师傅，可以叫他孪蛋」→ 当轮认得；
    换个会话问「李孪蛋是谁」→ 「没听过这号人」。因为这件事没有任何落点。

    挂 ``channel_user_id`` 而不是 ``person_id``：``persons`` 目前是 1:1 回填，
    跨渠道合并尚未发生；直接挂 ``person_id`` 会把一个未决定的问题提前固化。
    """

    __tablename__ = "person_aliases"

    tenant_id: Mapped[str] = mapped_column(Text)
    channel_instance_id: Mapped[str] = mapped_column(Text)
    alias: Mapped[str] = mapped_column(Text)
    channel_user_id: Mapped[str] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, server_default=text("1.0"))
    source_message_id: Mapped[str] = mapped_column(Text, nullable=False)
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        # 主键必须**显式命名**：``bind`` 用 ``ON CONFLICT ON CONSTRAINT
        # pk_person_aliases`` 做幂等写入，而隐式主键在 ``create_all``
        # 建出来的库里叫 ``person_aliases_pkey``——两边不一致就是
        # "离线测试全绿、真库上一跑就炸"。
        PrimaryKeyConstraint(
            "tenant_id",
            "channel_instance_id",
            "alias",
            "channel_user_id",
            name="pk_person_aliases",
        ),
        CheckConstraint("length(alias) BETWEEN 1 AND 12", name="ck_alias_length"),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_alias_confidence"),
        CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from", name="ck_alias_valid_interval"
        ),
        Index(
            "ix_aliases_lookup",
            "tenant_id",
            "channel_instance_id",
            "alias",
            postgresql_where=text("valid_to IS NULL"),
        ),
        Index(
            "ix_aliases_person",
            "tenant_id",
            "channel_instance_id",
            "channel_user_id",
            postgresql_where=text("valid_to IS NULL"),
        ),
    )


class EpisodeRow(Base):
    """Independent event memory; no changes to the stable-fact taxonomy."""

    __tablename__ = "episode_records"

    episode_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_type: Mapped[str] = mapped_column(Text, nullable=False)
    channel_instance_id: Mapped[str] = mapped_column(Text, nullable=False)
    subject_identity_id: Mapped[str] = mapped_column(Text, nullable=False)
    subject_channel_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.conversation_id", ondelete="CASCADE"), nullable=False
    )
    source_message_id: Mapped[str] = mapped_column(
        Text, ForeignKey("messages.message_id", ondelete="CASCADE"), nullable=False
    )
    context_message_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("messages.message_id", ondelete="CASCADE")
    )
    category: Mapped[str] = mapped_column(Text, nullable=False)
    quote: Mapped[str] = mapped_column(Text, nullable=False)
    context_quote: Mapped[str] = mapped_column(Text, nullable=False)
    event_date: Mapped[date] = mapped_column(Date, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    confirmations: Mapped[int] = mapped_column(Integer, nullable=False)
    visibility: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "category IN ('meal', 'leisure', 'significant', 'other')", name="ck_episode_category"
        ),
        CheckConstraint("visibility IN ('public', 'private')", name="ck_episode_visibility"),
        CheckConstraint("confirmations BETWEEN 1 AND 8", name="ck_episode_confirmations"),
        CheckConstraint("last_confirmed_at >= occurred_at", name="ck_episode_clock"),
        Index(
            "ix_episode_person",
            "tenant_id",
            "channel_instance_id",
            "subject_channel_user_id",
            "last_confirmed_at",
        ),
        Index("ix_episode_expiry", "expires_at"),
        Index("ix_episode_identity", "tenant_id", "subject_identity_id"),
    )


class EpisodeSourceRow(Base):
    __tablename__ = "episode_sources"

    message_id: Mapped[str] = mapped_column(
        Text, ForeignKey("messages.message_id", ondelete="CASCADE"), primary_key=True
    )
    episode_id: Mapped[str] = mapped_column(
        Text, ForeignKey("episode_records.episode_id", ondelete="CASCADE"), nullable=False
    )
    __table_args__ = (Index("ix_episode_sources_episode", "episode_id"),)


class EpisodeSourceBlockRow(Base):
    """Content-free tombstones prevent raw recall from reviving withdrawn sources."""

    __tablename__ = "episode_source_blocks"

    message_id: Mapped[str] = mapped_column(
        Text, ForeignKey("messages.message_id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    reason_code: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint(
            "reason_code IN ('private', 'expired', 'forgotten', 'record_withdrawn')",
            name="ck_episode_block_reason",
        ),
    )


class EpisodePrivacyRow(Base):
    __tablename__ = "episode_privacy"

    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.conversation_id", ondelete="CASCADE"), primary_key=True
    )
    subject_channel_user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_message_id: Mapped[str] = mapped_column(
        Text, ForeignKey("messages.message_id", ondelete="CASCADE"), nullable=False
    )


class EpisodeUsageRow(Base):
    """Metadata-only cost ledger, including rejected/no-memory classifier results."""

    __tablename__ = "episode_usage"

    usage_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    cached_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    cost_micro_usd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    __table_args__ = (Index("ix_episode_usage_time", "occurred_at"),)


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
    #: 习惯化（habituation）：上一个评价是什么、连续出现了几次、什么时候。
    #:
    #: **必须持久化**：不存的话每次从 0 开始，"第 4 次起反应明显变淡"
    #: 这件事永远不会发生，她就会一直以同等强度被同一件事激怒——这正是
    #: 第一阶段心情被打穿到 -1.0 的机制之一。
    last_appraisal: Mapped[str | None] = mapped_column(Text)
    appraisal_streak: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    appraisal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("valence >= -1 AND valence <= 1", name="ck_agent_moods_valence"),
        CheckConstraint("arousal >= 0 AND arousal <= 1", name="ck_agent_moods_arousal"),
        CheckConstraint("patience >= 0 AND patience <= 1", name="ck_agent_moods_patience"),
    )


class SocialNameRow(Base):
    __tablename__ = "social_names"

    source_message_id: Mapped[str] = mapped_column(
        Text, ForeignKey("messages.message_id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_type: Mapped[str] = mapped_column(Text, nullable=False)
    channel_instance_id: Mapped[str] = mapped_column(Text, nullable=False)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.conversation_id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    accepted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    private: Mapped[bool] = mapped_column(Boolean, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    __table_args__ = (
        CheckConstraint("length(name) <= 12", name="ck_social_name_length"),
        Index("ix_social_name_scope", "tenant_id", "channel_instance_id", "user_id"),
    )


class SocialRelationshipRow(Base):
    __tablename__ = "social_relationships"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    channel_type: Mapped[str] = mapped_column(Text, primary_key=True)
    channel_instance_id: Mapped[str] = mapped_column(Text, primary_key=True)
    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    familiarity: Mapped[float] = mapped_column(Float, nullable=False)
    warmth: Mapped[float] = mapped_column(Float, nullable=False)
    attitude: Mapped[float] = mapped_column(Float, nullable=False)
    interaction_count: Mapped[int] = mapped_column(Integer, nullable=False)
    last_interaction_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stonewalled_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("familiarity BETWEEN 0 AND 1", name="ck_social_familiarity"),
        CheckConstraint("warmth BETWEEN -1 AND 1", name="ck_social_warmth"),
        CheckConstraint("attitude BETWEEN -1 AND 1", name="ck_social_attitude"),
        CheckConstraint("interaction_count >= 0", name="ck_social_count"),
    )


class PersonSummaryRow(Base):
    """按人聚合的**投影**（熟人册读它，不读事件表）。

    为什么要有它：``person_encounters`` 的主键含 ``conversation_id``，同一个人
    在每个会话各一行（实测 26 行里同一个 wxid 占 5 行）。把它当"人级"表读有
    两个后果，2026-11-25 都真实发生过：① 一个活跃的人能把名额占满；② 按
    ``first_seen_at`` 排序时，聊了一个月的老熟人永远排不进前 N——私聊问
    「你都认识谁」她答"茶云和羊驼我真没印象"。

    **这是投影，不是事实源**：字段全部可由 ``person_encounters`` 重算，
    ``scripts/rebuild_person_summaries.py`` 能重建并对比漂移。任何写入都必须
    经过 ``SqlPersonSummaryRepository.refresh()``——那条路径和事件表的 upsert
    在同一个事务之后调用，失败只记 WARNING（熟人册退化，不影响回复）。
    """

    __tablename__ = "person_summaries"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    channel_instance_id: Mapped[str] = mapped_column(Text, primary_key=True)
    subject_channel_user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    #: 第一次见他的那个会话（"在哪认识的"）。
    first_conversation_id: Mapped[str] = mapped_column(Text, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    message_count: Mapped[int] = mapped_column(Integer, nullable=False)
    first_message_id: Mapped[str] = mapped_column(Text, nullable=False)
    first_quote: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    intro_kind: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'appeared'"))
    #: 这个投影是什么时候算出来的——排查漂移时比"看起来不对"有用得多。
    rebuilt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        # 熟人册的排序键：按"最近打交道"取前 N 个人。
        Index("ix_person_summaries_recent", "tenant_id", "channel_instance_id", "last_seen_at"),
        CheckConstraint("message_count > 0", name="ck_person_summary_count"),
        CheckConstraint("last_seen_at >= first_seen_at", name="ck_person_summary_clock"),
    )


class AgentStickerRow(Base):
    """她的表情架：**她见过或收藏过的每一张表情**，以及"为什么收它"。

    这张表要回答三类问题，缺一列都答不出来：

    1. **她能不能发这张** —— ``state``（只有 ``favorited`` 才进候选目录）。
    2. **为什么收的、什么时候收的** —— ``reason_code`` + ``score_parts`` +
       ``source_message_id``。三列一起才叫可追溯；只记一个分数，
       三个月后回看就是黑箱。
    3. **收进来有没有用** —— ``use_count`` / ``last_used_at``（从 ``outbox``
       回填的 relevance feedback）。一直没用过的图要能衰减掉。

    ``cool_until`` 是**自发的收藏**才有的冷静期：刚收完立刻甩出去是最强的机器
    指纹；但管理员明确要求"收藏这张并发出来"时它是 ``NULL``（立即可以用）。

    与 ``sticker_labels.json`` 的关系：那份文件是**离线打标的产物**，这里存的是
    **打标结果 + 她的决策**。文件丢了可以重打，决策丢了就不可重建。
    """

    __tablename__ = "agent_stickers"

    md5: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_instance_id: Mapped[str] = mapped_column(Text, nullable=False)
    #: 打标结果（substitutes / emotion / vad / scene / on_image_text …），见打标规范。
    labels: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    #: ``panel`` 收藏夹本来就有 / ``received`` 别人发的 / ``admin_order`` 管理员要求的
    source_kind: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'panel'"))
    #: ``shadow`` 只观察 / ``pending`` 想收 / ``favorited`` 已在面板 / ``disabled`` 停用
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'shadow'"))
    score: Mapped[float] = mapped_column(Numeric(4, 3), nullable=False, server_default=text("0"))
    #: 四维明细 ``{reaction, taste, novelty, social}``：调阈值前先看它是哪一维在给分。
    score_parts: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    #: 闭集：``admin_request`` / ``user_praise`` / ``reaction_high`` / ``taste_match`` / ``manual``
    reason_code: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'manual'"))
    source_message_id: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    source_identity_id: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    favorited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cool_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    use_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disabled_reason: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    __table_args__ = (
        CheckConstraint(
            "state IN ('shadow', 'pending', 'favorited', 'disabled')", name="ck_agent_sticker_state"
        ),
        CheckConstraint(
            "source_kind IN ('panel', 'received', 'admin_order')",
            name="ck_agent_sticker_source",
        ),
        CheckConstraint("score >= 0 AND score <= 1", name="ck_agent_sticker_score"),
        Index("ix_agent_stickers_state", "tenant_id", "channel_instance_id", "state"),
    )


class PersonaRoleBindingRow(Base):
    __tablename__ = "persona_role_bindings"

    binding_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_instance_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_type: Mapped[str] = mapped_column(Text, nullable=False)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    subject_id: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    variant: Mapped[str] = mapped_column(Text, nullable=False)
    bound_by: Mapped[str] = mapped_column(Text, nullable=False)
    bound_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "channel_type = 'wechat_desktop' AND agent_id <> subject_id",
            name="ck_persona_role_binding_scope",
        ),
        CheckConstraint(
            "(role = 'mother' AND variant = 'unspecified') OR "
            "(role = 'older_brother' AND variant IN ('unspecified', 'family', 'online'))",
            name="ck_persona_role_binding_type",
        ),
        Index(
            "uq_persona_role_active_subject",
            "tenant_id",
            "channel_instance_id",
            "agent_id",
            "subject_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index(
            "uq_persona_role_active_mother",
            "tenant_id",
            "channel_instance_id",
            "agent_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL AND role = 'mother'"),
        ),
    )


class PersonaRoleGrantRow(Base):
    __tablename__ = "persona_role_grants"

    grant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    binding_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("persona_role_bindings.binding_id", ondelete="CASCADE"),
        nullable=False,
    )
    conversation_id: Mapped[str] = mapped_column(Text, nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index(
            "uq_persona_role_active_grant",
            "binding_id",
            "conversation_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )


class SocialDeliveryRow(Base):
    __tablename__ = "social_deliveries"

    response_id: Mapped[str] = mapped_column(Text, primary_key=True)
    source_message_id: Mapped[str] = mapped_column(
        Text, ForeignKey("messages.message_id", ondelete="CASCADE"), nullable=False
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_type: Mapped[str] = mapped_column(Text, nullable=False)
    channel_instance_id: Mapped[str] = mapped_column(Text, nullable=False)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.conversation_id", ondelete="CASCADE"), nullable=False
    )
    expected_parts: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    received_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    appraisal: Mapped[str] = mapped_column(Text, nullable=False)
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    track_question_obligation: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    track_relationship: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    role_context_used: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'delivered', 'expired')", name="ck_social_delivery_status"
        ),
        Index("ix_social_delivery_pending", "conversation_id", "delivered_at", "queued_at"),
    )


class SocialDeliverySourceRow(Base):
    __tablename__ = "social_delivery_sources"

    response_id: Mapped[str] = mapped_column(
        Text, ForeignKey("social_deliveries.response_id", ondelete="CASCADE"), primary_key=True
    )
    message_id: Mapped[str] = mapped_column(
        Text, ForeignKey("messages.message_id", ondelete="CASCADE"), primary_key=True
    )
    __table_args__ = (Index("ix_social_delivery_sources_message", "message_id"),)


class RelationshipStateRow(Base):
    """**遗留**：早期按 ``(agent_id, channel_user_id)`` 存的关系状态。

    ⚠️ **不要写入**。关系的唯一事实源是 ``social_relationships``
    （``infrastructure/social.py``）：那张表带 ``tenant`` / ``channel_type`` /
    ``channel_instance_id``，能区分"微信里的他"和"企微里的他"，并且实际在推进
    （实测 197 次互动、熟悉度 1.0）。本表没有渠道维度，因此**无法与它对应**，
    写进去就是"关系"第二次分叉。

    现状（2026-11-25）：**0 行**。写入路径已删除（``AgentMindRepository.save_relationship``
    不再存在，``MindService.observe`` 也不再写它）。读取只剩两处遗留点：
    ``nudge`` 的冷落判断和 ``MindService.load`` 的无社会上下文回退——两者都只
    能读到空表，是已知缺口（进度文档 TD-15：要修得给这两处补渠道维度）。

    本表暂留而非删除，是因为删除要求先把上面两处读路径改到 ``social_relationships``；
    那属于"关系层统一"，与"死表清理"分开做。
    """

    __tablename__ = "relationship_states"

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    channel_user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    familiarity: Mapped[float] = mapped_column(Float, nullable=False, server_default=text("0"))
    warmth: Mapped[float] = mapped_column(Float, nullable=False, server_default=text("0"))
    #: "这会儿对他什么态度"。与 ``warmth``（长期感情）分开：
    #: 熟人被连怼两轮，感情几乎不动，但态度明显下行——这才是熟人之间的样子。
    attitude: Mapped[float] = mapped_column(Float, nullable=False, server_default=text("0"))
    interaction_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    last_interaction_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: 极端言行触发的"一段时间不理他"截止时间。
    #: **必须有到期**：第一阶段踩过的坑就是状态没有出路（心情打到地板再也回不来）。
    stonewalled_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "familiarity >= 0 AND familiarity <= 1", name="ck_relationship_familiarity"
        ),
        CheckConstraint("warmth >= -1 AND warmth <= 1", name="ck_relationship_warmth"),
        CheckConstraint("attitude >= -1 AND attitude <= 1", name="ck_relationship_attitude"),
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


class AgentReflectionSourceRow(Base):
    __tablename__ = "agent_reflection_sources"

    reflection_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("agent_reflections.reflection_id", ondelete="CASCADE"),
        primary_key=True,
    )
    message_id: Mapped[str] = mapped_column(
        Text, ForeignKey("messages.message_id", ondelete="CASCADE"), primary_key=True
    )
    __table_args__ = (Index("ix_agent_reflection_sources_message", "message_id"),)


class NudgeLogRow(Base):
    """拍一拍的流水。**必须落库，不能放内存。**

    需求是"同一人 5 分钟只回一次 / 每天最多 30 次"，如果计数放在进程内存里，
    通道一重启就归零——同一个人能在重连后无限拍。而且额度要**跨会话共享**
    （在 A 群拍和在 B 群拍算同一个人），所以落在带 ``channel_user_id`` 的表上。
    """

    __tablename__ = "nudge_log"

    nudge_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_id: Mapped[str] = mapped_column(Text, nullable=False)
    channel_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_id: Mapped[str] = mapped_column(Text, nullable=False)
    #: 这一次是**回**了（模板短回应）还是**忽略**了。忽略也要留痕：
    #: 否则"她为什么没反应"永远查不出来。
    responded: Mapped[bool] = mapped_column(Boolean, nullable=False)
    declined: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    """超过阈值后转为"玩笑式拒收"——那也是一条发出的消息，但不是回应拍一拍。"""
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index("ix_nudge_log_user_time", "agent_id", "channel_user_id", "occurred_at"),
        Index("ix_nudge_log_time", "agent_id", "occurred_at"),
    )


class AgentPreferenceRow(Base):
    """她从互动里**长出来**的偏好。

    与种子偏好（``config/preferences/*.json``）分开：那是设定，这是经历。
    与 ``fact_records`` 物理隔离：那是"用户说过的事实"，要能进证据池；
    她的偏好是她自己的，混进去会让门禁拿"她爱吃火锅"去核验她的话。
    """

    __tablename__ = "agent_preferences"

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    topic_key: Mapped[str] = mapped_column(Text, primary_key=True)
    topic: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    strength: Mapped[float] = mapped_column(Float, nullable=False)
    #: 推荐过这个东西的**人**（去重）。≥2 个不同的人推荐过才转正——
    #: 一个人重复三次只是他自己的爱好。
    endorsers: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    seen_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint("strength >= 0 AND strength <= 1", name="ck_pref_strength"),
        CheckConstraint("seen_count >= 1", name="ck_pref_seen_positive"),
        CheckConstraint("state IN ('curious', 'like', 'archived')", name="ck_pref_state"),
        Index("ix_agent_preferences_state", "agent_id", "state", "last_seen_at"),
    )


class AgentPreferenceSourceRow(Base):
    __tablename__ = "agent_preference_sources"

    agent_id: Mapped[str] = mapped_column(Text, primary_key=True)
    topic_key: Mapped[str] = mapped_column(Text, primary_key=True)
    message_id: Mapped[str] = mapped_column(
        Text, ForeignKey("messages.message_id", ondelete="CASCADE"), primary_key=True
    )
    endorser: Mapped[str] = mapped_column(Text, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["agent_id", "topic_key"],
            ["agent_preferences.agent_id", "agent_preferences.topic_key"],
            ondelete="CASCADE",
        ),
        Index("ix_agent_preference_sources_topic", "agent_id", "topic_key"),
    )
