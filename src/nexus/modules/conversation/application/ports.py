"""conversation 模块应用层的 Port 定义。

实现位于 infrastructure；应用层只依赖这些 Protocol，不依赖 SQLAlchemy。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from nexus.modules.conversation.application.social import SocialRepository
from nexus.modules.conversation.application.tasks import TaskRepository
from nexus.modules.conversation.domain.alias import AliasBinding
from nexus.modules.conversation.domain.autonomy import AutonomyBudget
from nexus.modules.conversation.domain.conversation import Conversation
from nexus.modules.conversation.domain.evidence import EvidenceRef
from nexus.modules.conversation.domain.knowledge import (
    Consent,
    KnowledgeEntry,
    KnowledgeKind,
    LockState,
)
from nexus.modules.conversation.domain.mind import (
    Habituation,
    Mood,
    Reflection,
    Relationship,
)
from nexus.modules.conversation.domain.preference import LearnedPreference
from nexus.modules.conversation.domain.send_quota import SendRecord
from nexus.modules.conversation.domain.sticker_policy import StickerUse
from nexus.modules.conversation.domain.sticker_shelf import (
    FavoriteReason,
    StickerHit,
    StickerLabel,
    StickerRecord,
    StickerSource,
    StickerState,
)
from nexus.modules.conversation.domain.value_objects import ConversationKind, IncomingMessage
from nexus.modules.conversation.domain.world_state import ConversationState
from nexus.modules.knowledge.api import FactAudience, FactView
from nexus.shared.application.uow import UnitOfWork


@dataclass(frozen=True, kw_only=True)
class InboundEventRecord:
    """入站事件的持久化形态（不含解析后的领域语义）。"""

    event_id: str
    tenant_id: str
    workspace_id: str | None
    channel_type: str
    channel_instance_id: str
    conversation_id: str
    message_id: str | None
    event_type: str
    occurred_at: datetime
    idempotency_key: str
    payload: Mapping[str, Any]


@dataclass(frozen=True, kw_only=True)
class OutboxMessage:
    """待投递的集成事件。与业务写入同事务落库。"""

    aggregate_type: str
    aggregate_id: str
    event_type: str
    payload: Mapping[str, Any]


@dataclass(frozen=True, kw_only=True)
class PendingMessage:
    """一条尚未走过参与决策的入站消息，连同它所属会话的归属信息。

    会话字段一并带出，是因为构造回复命令需要 ``tenant_id`` / ``kind``，
    而它们存在 ``conversations`` 上。分开查两次会让桥接层多一次往返，
    也更容易读到不一致的快照。

    ``channel_sequence`` 同时用于历史检索的游标：微信的 ``create_time``
    只到秒，同一秒内多条消息只能靠渠道序号定序。
    """

    message_id: str
    conversation_id: str
    tenant_id: str
    workspace_id: str | None
    channel_type: str
    channel_instance_id: str
    conversation_kind: ConversationKind
    sender_channel_user_id: str
    occurred_at: datetime
    content: Mapping[str, Any]
    channel_sequence: int | None = None


class InboundEventRepository(Protocol):
    async def add_if_absent(self, record: InboundEventRecord) -> bool:
        """已存在则返回 False，不做任何写入。

        唯一性由 ``(tenant_id, channel_instance_id, idempotency_key)`` 保证。
        """
        ...


class ConversationRepository(Protocol):
    async def get(self, conversation_id: str) -> Conversation | None: ...

    async def save(self, conversation: Conversation) -> None:
        """以 ``conversation.version`` 作为乐观锁写入；冲突时抛并发错误。"""
        ...


class MessageRepository(Protocol):
    async def add(
        self,
        conversation_id: str,
        message: IncomingMessage,
        content: Mapping[str, Any],
        *,
        memory_learning_blocked: bool = False,
        honor_group_learning: bool = False,
        group_learning_choice: bool | None = None,
    ) -> None: ...

    async def attach_observation(self, message_id: str, note: str) -> None:
        """把「她当时从这张图里看到了什么」挂到消息上，幂等。

        为什么挂在 ``messages.content`` 里而不是新表：这条观察**属于那条消息**，
        而历史窗口、证据池、遗忘按值清理都是按 ``messages`` 走的。另开一张表
        等于让"她记得"这件事绕开所有已有的边界，将来清理时要再补一遍。
        """
        ...


class MemoryLearningPolicyStore(Protocol):
    async def block(self, *, conversation_id: str, message_ids: Sequence[str]) -> None: ...

    async def blocked(
        self, *, conversation_id: str, message_ids: Sequence[str]
    ) -> frozenset[str]: ...

    async def group_learning_enabled(self, conversation_id: str, channel_user_id: str) -> bool: ...

    async def source_conversations(
        self,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        message_ids: Sequence[str],
    ) -> dict[str, str]: ...


@dataclass(frozen=True, kw_only=True)
class HistoryMessage:
    """对话历史里的一条消息。只带渲染需要的字段。"""

    message_id: str
    sender_channel_user_id: str
    occurred_at: datetime
    content: Mapping[str, Any]
    source_message_ids: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class ReplyTurn:
    """A queued reply decision, not a recaptured bubble or an unconfirmed guess."""

    message_id: str
    sender_channel_user_id: str
    occurred_at: datetime


@dataclass(frozen=True, kw_only=True)
class HistoryCursor:
    """历史检索的"当前消息"位置。

    三个字段就是定序键，缺一不可——微信时间戳只到秒，只靠时间无法区分
    同一秒内的多条消息（详见 ``ConversationHistoryQuery`` 的说明）。
    """

    occurred_at: datetime
    channel_sequence: int | None
    message_id: str

    @classmethod
    def of(cls, message: PendingMessage) -> HistoryCursor:
        return cls(
            occurred_at=message.occurred_at,
            channel_sequence=message.channel_sequence,
            message_id=message.message_id,
        )


class ConversationHistoryQuery(Protocol):
    """取某会话「当前消息之前」最近的若干条消息，供 Prompt 装配。

    只读、自己管理 session——被后台 worker 调用，不参与写事务。
    """

    async def recent_reply_turns(
        self, *, conversation_id: str, cursor: HistoryCursor, since: datetime, limit: int
    ) -> Sequence[ReplyTurn]:
        """Return chronological reply decisions whose source is strictly before cursor."""
        ...

    async def recent_messages(
        self,
        *,
        conversation_id: str,
        cursor: HistoryCursor,
        limit: int,
    ) -> Sequence[HistoryMessage]:
        """按时间升序返回（最旧的在前），便于直接拼成时间线。

        **必须用与待处理消息同一套排序键做严格元组比较，不能只比时间。**
        微信的 ``create_time`` 只到秒：同一秒内连发两条时：
        * 用 ``occurred_at < before`` → 上一条被一起排掉，历史永远是空的；
        * 用 ``occurred_at <= before`` + 排除当前 id → 会把**还没轮到**的
          下一条也算进历史，模型看到"未来的问题"，表现就是答非所问。

        两次错误都是实测踩到的，所以这里用完整的 ``(occurred_at,
        channel_sequence, message_id)`` 三元组做定序。
        """
        ...

    async def recent_speakers(
        self,
        *,
        conversation_id: str,
        since: datetime,
        limit: int,
    ) -> Sequence[str]:
        """这个会话里**最近说过话**的人（去重后的渠道身份，最近说的在前）。

        与 ``recent_messages`` 的区别是**回看长度**：那个只覆盖 Prompt 里
        那十几条，这个是一条 ``DISTINCT`` 查询，可以看三十天。

        为什么需要它：真 @ 人之前得先知道"能 @ 谁"。2026-11-24 实测，
        用户让她 @ 李孬蛋，她答「@不了，他不在我能叫到的名单里」——
        因为候选名单只来自最近十几条历史，而李孬蛋当天没在那个群说过话，
        尽管他在那个群有 400+ 条历史消息、她也认得他的名字。
        **"认得"不等于"刚说过话"**。
        """
        ...


class PendingMessageQuery(Protocol):
    """回答"有哪些入站消息还没决定过要不要回"。

    "决定过"以 ``chat_actions.target_message_id`` 为准：那张表每次决策都写
    一条（**包括 no_reply**），本身就是"这条我想过没有"的审计流。复用它
    不需要新表，也不会出现"审计说没想过、队列说处理过了"的两份真相。

    查询失败意味着桥接这一轮放弃，消息不会被误标为已处理——那正是我们要的
    失败方向。
    """

    async def find_pending(
        self,
        *,
        since: datetime,
        exclude_sender: str | None,
        limit: int,
    ) -> Sequence[PendingMessage]:
        """按 ``occurred_at`` 升序返回 ``since`` 之后、未决策过的消息。

        ``exclude_sender`` 用于滤掉 Agent 自己发的消息。允许为 None 只是
        为了测试方便；生产路径上必须传自身渠道身份，否则会自问自答。
        """
        ...

    async def find_open_threads(self, *, since: datetime, limit: int) -> Sequence[PendingMessage]:
        """每个会话的**最后一条**消息，只要它还是"话头的最末端"（P5）。

        与 ``find_pending`` 的区别是**不看决策过没有**：主动发起恰恰是针对
        那些已经决定过"不回"的消息——当时没答，现在回头看它是不是还悬着。

        **只返回私聊**（``kind='direct'``）。群聊主动开口是最容易被判机器的
        行为，本期不做（见 P 系列文档 §6.4）。过滤放在 SQL 里而不是上层：
        让"什么会话能被主动开口"只有一个事实来源。
        """
        ...


class StickerUsageQuery(Protocol):
    """回答"这个会话最近发过哪些表情、什么时候发的"。

    **为什么要有它**：表情的使用频率必须按**真正发出去的时间**算。
    第一版把它放在 ``ReplyGenerator`` 的内存 deque 里，计入的是"生成次数"
    （含被门禁打回后重生成），窗口按"条数"（活跃群里 6 条 ≈ 6 分钟），
    进程一重启就清零——三处都让闸门形同虚设，真机表现为"老是同一张"。

    数据来源是通道回读微信消息后记录的发送确认。
    """

    async def recent_sticker_uses(
        self, *, conversation_id: str, since: datetime
    ) -> Sequence[StickerUse]: ...

    async def recent_global_sticker_uses(self, *, since: datetime) -> Sequence[StickerUse]:
        """**跨会话**的最近使用记录（不带会话收窄）。

        单会话视角看不出"她今天在四个群里各发了一遍同一张"——2026-11-25 实测
        同一张累计 72 次（占全部表情 46%），每一处单独看都合规。
        """
        ...


class StickerShelfQuery(Protocol):
    """读表情架：这张是哪一刻收的、为什么收、现在能不能用。"""

    async def get(self, *, md5: str) -> StickerRecord | None: ...

    async def favorited(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        limit: int = 200,
    ) -> Sequence[StickerRecord]: ...

    async def record_use(self, *, md5: str, at: datetime) -> None:
        """记一次真实使用（relevance feedback：收进来却从没用过的图要能衰减）。"""
        ...

    async def count_favorited_since(
        self, *, tenant_id: str, channel_instance_id: str, since: datetime
    ) -> int:
        """今天已经收了几张（额度在**真正写进面板**那一侧计数）。"""
        ...


class StickerShelfWriter(Protocol):
    """写表情架。**唯一写入口**——别处不要直接改这张表。"""

    async def upsert_seen(
        self,
        *,
        md5: str,
        tenant_id: str,
        channel_instance_id: str,
        labels: StickerLabel | None,
        source_kind: StickerSource,
        source_message_id: str = "",
        source_identity_id: str = "",
        seen_at: datetime,
        state: StickerState | None = None,
    ) -> StickerRecord:
        """ "我又见到这张了"：新图插入，老图只更新标签/末次见到。"""
        ...

    async def decide(
        self,
        *,
        md5: str,
        score: float,
        score_parts: Mapping[str, float],
        reason_code: FavoriteReason,
        decided_at: datetime,
        state: StickerState,
        cool_until: datetime | None = None,
    ) -> None:
        """落评分与理由。``state`` 由调用方给（影子模式下是 ``shadow``）。"""
        ...

    async def mark_favorited(self, *, md5: str, at: datetime) -> None:
        """面板回读成功之后才调用——**这是"能不能发"的唯一开关**。"""
        ...

    async def disable(self, *, md5: str, reason: str, at: datetime) -> None: ...


class StickerInboundQuery(Protocol):
    """这条入站消息里带了哪些**原生表情**的微信 md5。

    收藏决策发生在"回复生成之后"（reaction 只有那时才有），而
    ``ProduceResponseCommand.message`` 只承载标识、不带正文，所以要从
    ``messages.content`` 现查一行——它是唯一事实来源，且只查一行。
    """

    async def stickers_in(self, message_id: str) -> tuple[str, ...]: ...


class StickerRetriever(Protocol):
    """向量检索 + 索引。没有 embedding 能力时整体降级为空（调用方退回标签清单）。"""

    @property
    def enabled(self) -> bool: ...

    async def index(self, *, tenant_id: str, items: Mapping[str, StickerLabel]) -> int:
        """把"还没索引过"的标签写进向量库；已索引的不再花钱嵌一次。"""
        ...

    async def search(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        query: str,
        limit: int,
        exclude: Sequence[str] = (),
        now: datetime | None = None,
        exploration_hours: int = 72,
    ) -> Sequence[StickerHit]:
        """按"想说的那句话"取候选；只返回 ``favorited`` 且过了冷静期的。"""
        ...


class NamedPeopleQuery(Protocol):
    """回答"这句话里提到了哪些**本会话认识的人**"。

    **为什么在会话模块而不是知识模块**：称呼（``social_names``）属于会话模块，
    人本身与画像属于知识/身份模块。让知识模块去读会话的表是跨模块数据耦合，
    所以这里只做"名字 → 渠道身份"的映射，画像仍由调用方按身份去查。

    用途（P7-R4）：群里有人问「洋哥是谁」时，把洋哥的画像一起带进 Prompt。
    在此之前画像只按**当前发言人**取，所以"被介绍过的人"在被别人提起时
    完全不可见——真实事故里她答「真没想起来，我确实没见过这人」。
    """

    async def people_named_in(
        self,
        *,
        conversation_id: str,
        text: str,
        any_conversation: bool = False,
    ) -> Sequence[tuple[str, str]]:
        """返回 ``[(称呼, channel_user_id)]``，按称呼长度降序（长名字优先匹配）。

        ``any_conversation=True`` 时不限于"在这个会话说过话"——私聊用它：
        被问到的人可能从没在这个私聊说过话，而"认得"和"在这里说过话"
        是两件事。群聊必须保持会话内（R1 红线）。
        """
        ...


class ConversationStateRepository(Protocol):
    """World State 快照的读写。

    ``state`` 是 ``conversations`` 行上的 JSONB 列。读不到行返回 None
    （由调用方决定用默认空状态还是报错），避免把"会话不存在"和
    "状态为空"混为一谈。
    """

    async def load(self, conversation_id: str) -> ConversationState | None: ...

    async def save(self, conversation_id: str, state: ConversationState) -> None:
        """行不存在时抛 ``NotFoundError``。"""
        ...

    async def set_group_pause(self, conversation_id: str, until: datetime | None) -> None:
        """Update only the group-control JSON key; normal state saves must preserve it."""
        ...


class AutonomyBudgetRepository(Protocol):
    """自治预算快照的读写。行不存在返回 None，由调用方用 ``AutonomyBudget.full`` 初始化。"""

    async def get(self, conversation_id: str) -> AutonomyBudget | None: ...

    async def save(self, conversation_id: str, tenant_id: str, budget: AutonomyBudget) -> None: ...


class ChatActionRepository(Protocol):
    """Agent 行为审计流。**每次决策都要记**，包括"决定不回复"。"""

    async def record(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        kind: str,
        occurred_at: datetime,
        target_message_id: str | None = None,
        reason_code: str | None = None,
        model_reason: str | None = None,
        cost_micro_usd: int = 0,
    ) -> None: ...


class SendLedgerQuery(Protocol):
    """最近发送流水的只读查询（W2 配额用）。

    **数据源就是 ``chat_actions`` 里 ``kind='reply'`` 的行**，不另建
    ``send_ledger`` 表。那张审计流本来就是"我们决定要发"的事实，再造一张
    独立的账本会让"这个会话发过几条"有两个来源，迟早漂移——而配额算错的
    后果是"该说的不说"或"说太多被封"，两个方向都不能接受。

    它自己管理 session 生命周期：被后台 worker 调用，不参与任何写事务。
    """

    async def recent_sends(
        self, *, conversation_id: str, since: datetime
    ) -> Sequence[SendRecord]: ...

    async def count_proactive(self, *, since: datetime) -> int:
        """**跨所有会话**的主动发言条数（全局兜底额度用）。

        与 ``recent_sends`` 分开而不是加个参数：两者的作用域不同，
        混成一个方法会让"这次查的是哪个群"变成第 N 个隐式约定。
        """
        ...

    async def last_agent_speech_at(self, *, conversation_id: str) -> datetime | None:
        """她在这个会话里最近一次真的说出话的时刻（轮次水位）。

        ``None`` = 她还没在这个会话里说过话。判定"这条消息是不是已经被上一轮
        覆盖过了"靠它，见 ``AutoReplyWorker._covered_by_turn``。

        **必须是送达时刻，不是决策时刻**：两者相差几十秒（打字时间），而
        "她在打字期间到达的消息"恰好落在这一段里——用决策时刻会把它判成下一轮。
        """
        ...


class InterestScorer(Protocol):
    """「这条消息和这个人的兴趣有多相关」，0~1（W4）。

    **为什么要单独一个 Port**：判断"要不要主动插话"需要一个分数，而这个
    分数不该由模型逐条打分——那会让**每一条**群消息都多烧一次调用，成本、
    延迟、以及"每条都在判断"这个行为本身都更可疑。用本地 embedding 算
    相似度，毫秒级、零额外调用。
    """

    async def score(self, *, text: str | None, terms: Sequence[str]) -> float: ...


class InterestProfile(Protocol):
    """某人的兴趣词条。由 knowledge 模块实现，组合根注入。

    故意与 ``ConversationMemory`` 分开：那个协议已经有一堆 fake，往里加方法
    会让每个 fake 都得"实现"一个它不关心的方法。用小协议换少踩一次
    "AttributeError 只有运行时才炸"的坑。
    """

    async def interest_terms(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
    ) -> Sequence[str]: ...


class EvidenceRepository(Protocol):
    """证据引用的存在性查询。

    只负责回答"这些引用里哪些是真的"，不负责判断够不够用——
    那是 ``verify_claims`` 的职责。
    """

    async def find_existing(
        self,
        refs: Sequence[EvidenceRef],
        *,
        conversation_id: str,
        requester: str | None = None,
        at: datetime | None = None,
        target_message_id: str | None = None,
    ) -> set[str]:
        """返回**真实存在且归属于该会话**的引用（``raw`` 形态）。

        会话归属是硬约束：``messages.message_id`` 虽然是全局主键，
        但允许引用其他会话的消息等于开了跨会话信息泄露的口子。
        未接入的类型（当前 ``fact`` / ``doc``）一律不返回，
        由调用方降级处理，而不是假装它存在。
        """
        ...


class OutboxRepository(Protocol):
    async def add(self, message: OutboxMessage) -> None: ...


@dataclass(frozen=True, kw_only=True)
class MoodState:
    """心情快照 + 演化时间 + 习惯化进度。三者必须一起读，否则算出来的衰减是错的。"""

    mood: Mood
    evolved_at: datetime
    habituation: Habituation = field(default_factory=Habituation)


class AgentMindRepository(Protocol):
    """心情与**遗留**关系状态的读写。

    **为什么不塞进 ``ConversationState``**：那是"这段对话现在到哪了"
    （未回答的问题、话题），是每段会话一份；而心情是全局的、关系是每人一份。
    塞进会话状态会让"在群里心情好、私聊心情差"这种事凭空出现。

    2026-11-25：关系的**唯一事实源**是 ``social_relationships``
    （``infrastructure/social.py``，带 tenant/渠道维度、按人聚合）。这里的
    ``load_relationship`` / ``save_relationship`` 指向遗留表
    ``relationship_states``，它只按 ``(agent_id, channel_user_id)`` 存、
    **没有渠道维度**，因此无法与 ``social_relationships`` 对应。实测该表 0 行：
    回复路径总是带上 social 上下文（``relationship_override``），于是
    ``MindService.observe`` 的写入分支从不触发。

    现在**冻结写入**（``save_relationship`` 已从本协议删除）：留着它只会让
    "关系"第二次分叉。读仍然保留给 ``nudge`` 的冷落判断——那是已知缺口，
    见进度文档 TD-15（要修得给这两处补上渠道维度，否则只能读空表）。
    """

    async def load_mood(self, agent_id: str) -> MoodState | None:
        """返回心情 + 演化到哪一刻 + 习惯化进度。没有记录返回 None。"""
        ...

    async def save_mood(self, agent_id: str, state: MoodState, *, now: datetime) -> None: ...

    async def load_relationship(
        self, *, agent_id: str, channel_user_id: str
    ) -> Relationship | None: ...


class NudgeLedger(Protocol):
    """拍一拍的额度流水（第二阶段）。

    **必须落库**：需求是"同一人 5 分钟只回一次 / 每天最多 30 次"，
    计数放内存里通道一重启就归零，同一个人能在重连后无限拍。
    额度还要**跨会话共享**——在 A 群拍和在 B 群拍算同一个人。
    """

    async def recent_user_nudges(
        self, *, agent_id: str, channel_user_id: str, since: datetime
    ) -> Sequence[tuple[datetime, bool]]:
        """某人自 ``since`` 起的拍一拍记录 ``(occurred_at, responded)``。"""
        ...

    async def count_unit(self, *, agent_id: str, since: datetime) -> int:
        """全局窗口内的**已回应**次数（日额度用）。"""
        ...

    async def record(
        self,
        *,
        agent_id: str,
        channel_user_id: str,
        conversation_id: str,
        responded: bool,
        declined: bool,
        occurred_at: datetime,
    ) -> None: ...


class PersonMessageQuery(Protocol):
    """某人**跨所有会话**的近期发言（第二阶段）。

    用户的要求是"在 A 群认识的人，B 群和私聊都该记得"。关于这个人的
    **事实**早就按人存了（``ConversationMemory.describe`` 走 identity），
    真正缺的是反思的输入：它以前只看当前会话，于是群里认识的人永远没有
    "她对他的判断"。

    **只读用途、只喂反思**：绝不用于往 prompt 里塞对话原文。
    跨会话复述原话会把私聊内容泄露给群里第三方——那是硬约束（见
    ``EvidenceRepository.find_existing`` 的会话归属说明）。
    """

    async def recent_by_person(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        exclude_sender: str,
        limit: int,
    ) -> Sequence[HistoryMessage]: ...


class AgentThoughtRepository(Protocol):
    """内心独白。只写不读——它不参与任何生成决策，纯粹是可回放的证据。

    现在没人读它是正常的：它存在的意义是"事后能回答她当时在想什么"，
    以及将来给反思层当输入。
    """

    async def record(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        message_id: str | None,
        thought: str,
        appraisal: str,
        occurred_at: datetime,
    ) -> None: ...


class AgentReflectionRepository(Protocol):
    """反思的读写与限流统计。"""

    async def recent(
        self,
        *,
        agent_id: str,
        subject_id: str,
        limit: int,
        require_sources: bool = False,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> Sequence[Reflection]: ...

    async def add(
        self, reflection: Reflection, *, agent_id: str, subject_id: str, conversation_id: str | None
    ) -> None: ...

    async def count_since(self, *, agent_id: str, since: datetime) -> int: ...

    async def last_created_at(self, *, agent_id: str, subject_id: str) -> datetime | None: ...


class MindContext(Protocol):
    """心智状态需要的**最小**上下文：心情/关系仓储、反思仓储。

    偏好仓储**刻意不在这里**：``PreferenceService`` 需要的是整个工作单元
    （它要 ``commit``），收窄到这块协议只会让两边都不好用。

    刻意不收整个 ``ConversationUnitOfWork``：``MindService`` 只用这两块，
    把参数收窄之后单元测试可以用轻量替身，而不必伪造一个完整事务上下文
    ——``cast`` 出来的假 UoW 在 mypy 下永远"对"，只有运行时才 ``AttributeError``。

    用只读属性而不是可变属性声明：可变属性要求替身的类型与协议**完全相同**
    （不变型），而替身总会多带几个记录用的字段，于是一个字都不兼容。
    """

    @property
    def mind(self) -> AgentMindRepository: ...

    @property
    def reflections(self) -> AgentReflectionRepository: ...


class PreferenceMatcher(Protocol):
    """消息与**她**的偏好相关度，按偏好逐条打分。

    **与 ``InterestScorer`` 的关键区别**：后者算的是"和**发送者**的兴趣有多像"，
    语义是错的（群里 A 聊他自己喜欢的摄影，她凭什么插话？）。
    这条算的是"和**她自己**的偏好有多像"。

    **必须逐条返回，不能只返回一个总分**：调用方要按"命中强度 × 偏好强度"
    加权，还要知道命中的是喜欢还是讨厌——两者的语气指引完全不同。
    """

    async def score_groups(
        self, *, text: str | None, groups: Mapping[str, Sequence[str]]
    ) -> dict[str, float]: ...

    async def score_groups_batch(
        self, *, texts: Sequence[str | None], groups: Mapping[str, Sequence[str]]
    ) -> tuple[dict[str, float], ...]: ...


class PreferenceRepository(Protocol):
    """长出来的偏好（``agent_preferences``）。

    **种子偏好不走这里**：那是设定（文件），这是经历（表）。
    """

    async def active(
        self,
        agent_id: str,
        *,
        require_sources: bool = False,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> Sequence[LearnedPreference]:
        """``curious`` + ``like`` 两类，按强度降序。归档的不返回。"""
        ...

    async def candidates(
        self,
        agent_id: str,
        *,
        since: datetime,
        require_sources: bool = False,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> Sequence[tuple[str, tuple[str, ...], int]]:
        """``(topic_key, endorsers, seen_count)``——给 G2 交叉验证用。"""
        ...

    async def record_candidate(
        self,
        *,
        agent_id: str,
        topic_key: str,
        topic: str,
        endorser: str,
        occurred_at: datetime,
        source_message_id: str | None = None,
        tenant_id: str | None = None,
        channel_type: str | None = None,
        channel_instance_id: str | None = None,
    ) -> None:
        """记一次"某人推荐了某样东西"。

        **``endorser`` 必须是别人**（``sender != agent``）。这是防回音室的
        第一道闸门 G1，由调用方保证。
        """
        ...

    async def promote(
        self, *, agent_id: str, topic_key: str, state: str, strength: float
    ) -> None: ...

    async def decay(
        self, *, agent_id: str, now: datetime, half_life_days: int, archive_days: int
    ) -> int:
        """按"多久没人提起"降权/归档。返回归档条数。

        ``now`` 由调用方传入而不是仓储自己读时钟：可重放、可测。
        """
        ...


class ConversationUnitOfWork(UnitOfWork, Protocol):
    """conversation 模块的事务上下文，向用例暴露共享同一会话的仓储。"""

    inbound_events: InboundEventRepository
    conversations: ConversationRepository
    messages: MessageRepository
    states: ConversationStateRepository
    budgets: AutonomyBudgetRepository
    actions: ChatActionRepository
    evidence: EvidenceRepository
    outbox: OutboxRepository
    mind: AgentMindRepository
    thoughts: AgentThoughtRepository
    reflections: AgentReflectionRepository
    nudges: NudgeLedger
    preferences: PreferenceRepository
    social: SocialRepository
    tasks: TaskRepository


@dataclass(frozen=True, kw_only=True)
class EvidenceItem:
    """证据池里的一条：引用 + 可读文本。

    池是**服务端构造**的——只放本轮真的喂给过模型的材料（最近对话、召回片段、
    画像事实）。所以"引用在池里"这件事本身就是一层核验：模型不可能引用一条
    我们没给它的材料。``verify_claims`` 仍会拿 ``msg`` 引用去查库核对会话归属，
    那是第二道闸。
    """

    ref: str
    text: str


class MemoryObservation(Protocol):
    @property
    def error(self) -> str | None: ...

    @property
    def source_blocked(self) -> bool: ...


class ConversationMemory(Protocol):
    """对某人已有印象的读写。由 knowledge 模块实现，组合根注入。

    会话模块只声明它需要的两个方法，不 import 知识模块的任何内部类型——
    模块间只经 ``modules.X.api`` 通信，而这是更松的耦合：连 api 都不依赖。
    """

    async def facts_for(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        audience: FactAudience | None = None,
    ) -> tuple[FactView, ...]: ...

    async def describe(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        display_name: str | None = None,
        include_sensitive: bool = True,
    ) -> str:
        """返回拼进 Prompt 的「已知信息」文本；没有任何记忆时返回空串。

        ``include_sensitive=False`` 时不注入"不便公开"的那几类事实（群聊用）。

        **不得抛异常**：记忆是增强项，它坏了最多让回复变笨，
        不该让整条链路失败。实现方必须自己吞掉异常。
        """
        ...

    async def evidence(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        display_name: str | None = None,
        include_sensitive: bool = True,
    ) -> Sequence[tuple[str, str]]:
        """同上，但返回 ``(ref, 文本)`` 列表，``ref`` 形如 ``fact:<fact_id>``。

        为什么单独开一个方法而不是让 ``describe`` 返回结构：``describe`` 的输出
        直接进 Prompt，格式改动会改变模型行为；而证据池只在开启陈述核验时才需要。
        两者用途不同，混在一起会让"只想看画像"的调用方被迫多拿一堆东西。

        同样**不得抛异常**，失败返回空序列。
        """
        ...

    async def observe(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        conversation_id: str,
        source_message_id: str,
        text: str,
        history: str,
        occurred_at: datetime,
        workspace_id: str | None = None,
        display_name: str | None = None,
    ) -> MemoryObservation:
        """记录当前消息中有原文证据的事实；历史只能作上下文，不能作事实来源。

        同样不得抛异常。
        """
        ...

    async def source_invalidated(self, *, tenant_id: str, source_message_id: str) -> bool:
        """查询来源防复活标记；查询失败时必须向调用方报告。"""
        ...


class MemorySourceCorrector(Protocol):
    """Snapshot and invalidate user-memory sources before reply generation."""

    async def source_message_ids(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        include_sensitive: bool,
    ) -> tuple[str, ...]: ...

    async def invalidate_source(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        source_message_id: str,
        correction_message_id: str,
        at: datetime,
    ) -> int: ...


@dataclass(frozen=True, kw_only=True)
class RecalledMessage:
    """语义检索命中的一条更早的对话。

    与 ``HistoryMessage`` 的区别：那个是"最近 N 条"，这个是"和这句最相关的
    另外几条"，可能来自很久以前，也可能与最近窗口重叠（重叠由调用方去重）。
    """

    message_id: str
    sender_channel_user_id: str
    occurred_at: datetime
    text: str
    score: float = 0.0
    source_message_ids: tuple[str, ...] = ()
    conversation_name: str = ""
    """跨会话召回时这条话**是在哪个会话**说的（C3/D5）。

    空 = 当前会话。渲染时必须写出来：不带来源的回忆，模型编一句用户也没法校验。
    """


class ForgetIntercept(Protocol):
    """遗忘门对一条消息的处理结果。

    只需要两个字段：回什么、属于哪一类（用于审计码）。刻意不让会话模块
    认识知识的 ``ForgetOutcome`` 等内部类型。
    """

    @property
    def reply(self) -> str: ...

    @property
    def action(self) -> str: ...


class MemoryForgetGate(Protocol):
    """识别并处理「用户要求忘掉某些记忆」。

    做成"门"而不是"让模型自己决定要不要删"：删除不可逆，模型误判一次
    就永久丢数据。门只做两件事——识别意图后**先问**，用户明确确认后才执行。

    返回 ``None`` 表示这条消息与遗忘无关，走正常回复。
    **不得抛异常**：门坏了最多是"这句话没被当成遗忘请求"。
    """

    async def intercept(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        text: str,
        at: datetime,
    ) -> ForgetIntercept | None: ...


class CommitmentMemoryManager(Protocol):
    """Source-backed, conversation-local commitment records."""

    async def intercept(
        self,
        *,
        tenant_id: str,
        workspace_id: str | None,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        conversation_id: str,
        source_message_id: str,
        text: str,
        at: datetime,
    ) -> ForgetIntercept | None: ...

    async def describe(
        self, *, tenant_id: str, conversation_id: str, channel_user_id: str
    ) -> str: ...

    async def source_references(
        self, *, tenant_id: str, conversation_id: str
    ) -> tuple[str, ...]: ...


class EpisodicRecall(Protocol):
    """对「更早说过的话」做语义召回。

    为什么需要它：``recent_messages`` 只覆盖最近十几条。私聊里三天前提过的
    一件事，一旦滑出窗口就永远召不回来——模型只能要么装傻、要么编。
    画像（``ConversationMemory``）补不了这个缺口：画像存的是稳定属性，
    不是对话情节。

    两个方法都**不得抛异常**：召回是增强项，坏了最多答得笨一点。
    """

    async def index(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        messages: Sequence[HistoryMessage],
        raise_on_failure: bool = False,
    ) -> int:
        """把消息写入向量索引，返回新写入条数。

        已索引过的（同一模型同一版本）不能重复写入——``embeddings`` 的唯一
        约束会挡，但调用方也应在同一条消息可能被多次看到时保持幂等。
        """
        ...

    async def recall(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        query: str,
        exclude_message_ids: Sequence[str] = (),
        limit: int = 5,
        senders: Sequence[str] | None = None,
    ) -> Sequence[RecalledMessage]:
        """按与 ``query`` 的语义相似度找更早的相关消息，按相关性降序。

        ``senders`` 用于**群聊**：只召回这些发言人说过的话。

        为什么群聊必须按发言人收窄：召回结果会进两处——Prompt 的「更早的相关
        对话」和陈述核验的证据池。不收窄的话，回答 A 时会召回 B 说过的话，
        于是（a）模型把 B 的情况安到 A 头上（"你在成都吧"），
        （b）B 那条消息还会被当成"A 的陈述"的证据，让核验误判通过。
        私聊不需要收窄：会话里本来就只有两个发言人。
        """
        ...

    async def recall_across(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        query: str,
        sender: str,
        exclude_message_ids: Sequence[str] = (),
        limit: int = 5,
    ) -> Sequence[RecalledMessage]:
        """在**别的会话**里找这个人自己说过的话（C3）。

        只由私聊触发、只收窄到 ``sender`` 本人：把别人说的话搬进私聊等于让
        第三方的话进入证据池（R2）；群里更是红线（R1）。实现缺这个方法时
        调用方按"没有跨会话记忆"处理，不能因此拒绝回复。
        """
        ...


class PendingTeachingStore(Protocol):
    async def resolve_quote(
        self,
        scope: tuple[str, str, str, str],
        *,
        quoting_message_id: str,
        quoted_message_id: str | None,
        quoted_text: str,
    ) -> tuple[str, str] | None: ...

    async def begin(
        self,
        scope: tuple[str, str, str, str],
        *,
        kind: KnowledgeKind,
        message_id: str,
        opened_at: datetime,
        expires_at: datetime,
    ) -> None: ...

    async def pending(
        self, scope: tuple[str, str, str, str], *, at: datetime, instruction_id: str | None = None
    ) -> tuple[KnowledgeKind, str] | None: ...

    async def capture(
        self,
        entry: KnowledgeEntry,
        *,
        pending_message_id: str | None,
        require_unique_pending: bool = False,
    ) -> KnowledgeEntry | None: ...


class AgentKnowledgeStore(Protocol):
    """授知库仓储（D1）。**按主题去重**：

    键是 ``(tenant, channel_instance, agent, topic)``：同一个主题只能有一条生效版本，
    否则她会把同一段话用两个版本同时背出来。
    """

    async def supersede_and_add(self, entry: KnowledgeEntry) -> None:
        """新版本写入：同 topic 的 ACTIVE 先被 superseded。

        必须**同一事务**里做完 supersede，否则会出现"两条 ACTIVE"
        的中间态；自引用外键因此要求 DEFERRABLE，不能改成普通外键。
        """
        ...

    async def active(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        agent_id: str,
        limit: int = 20,
    ) -> Sequence[KnowledgeEntry]:
        """按 ``valid_from`` 降序取 ACTIVE 条目。"""
        ...

    async def matching(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        agent_id: str,
        text: str,
        limit: int = 5,
    ) -> Sequence[KnowledgeEntry]:
        """按 ``text`` 匹配 ACTIVE 条目（共享的也算）。

        这里只做召回，不判分寸——能不能说出去由 ``visible()`` 判，
        因为那一层才知道私聊还是群聊、谁是授知人。
        """
        ...

    async def set_lock(
        self,
        *,
        knowledge_id: str,
        lock_state: LockState,
        consent: Consent,
    ) -> None: ...

    async def forget_by_source(self, *, tenant_id: str, source_message_id: str) -> int: ...


class FactRecorder(Protocol):
    """把一条已判定的事务事实写进画像（F4）。

    为什么要单独开一个 Port：事实属于 knowledge 模块，会话模块不能直接写它的表。
    实现由组合根从 ``ConversationMemory`` 注入。
    """

    async def record_fact(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        conversation_id: str,
        predicate: str,
        scope: str,
        value: str,
        at: datetime,
        source_message_id: str,
        evidence_text: str = "",
        raise_on_failure: bool = False,
    ) -> bool: ...


class ChannelDisplayNames(Protocol):
    """渠道坐标 → 显示名（昵称/备注）。

    **为什么在会话模块只声明协议**：显示名属于身份（``channel_identities``），
    会话模块读它就是跨模块读别人的表。组合根把 identity 模块的实现注入进来。
    """

    async def names(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        channel_user_ids: Sequence[str],
    ) -> Mapping[str, str]: ...


class PersonAliasStore(Protocol):
    """人物称呼的持久化。

    只有两件事：把一个称呼绑到人身上、把称呼反查回人。
    不提供"猜这两个名字像不像"——那是语义推断，猜错会一直错下去。
    """

    async def bind(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        aliases: Sequence[str],
        channel_user_id: str,
        source_message_id: str,
        at: datetime,
    ) -> int: ...

    async def resolve(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        alias: str,
        conversation_id: str | None = None,
    ) -> tuple[str, ...]: ...

    async def aliases_of(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        channel_user_id: str,
        conversation_id: str | None = None,
    ) -> Sequence[AliasBinding]:
        """这个人所有的现用称呼（按绑定先后）。

        用来渲染"茶云（也叫 少萝、萝莉、宝宝）"——熟人册只写显示名时，
        用户问"少萝是谁"她答不知道，而少萝就是同一个人。
        """
        ...
