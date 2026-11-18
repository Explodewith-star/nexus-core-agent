"""她学东西、用东西的两条动作（D1 + D2 的应用层）。

这一层只做三件脏活，判定逻辑都在 ``domain/knowledge.py`` 里（可重放）：

1. **跨消息接力**：「我教你一段话」和正文是两条消息，中间隔着几秒。
   这里用一个带 TTL 的进程内提示记住"刚才有人在教她"，下一条长消息就当作正文。
   刻意不落库：这个状态的有效期只有几十秒，丢了等价于今天的行为，不会更糟。
2. **敏感度**：隐私黑名单在 knowledge 模块（``knowledge.api``），这里只把结果传进去，
   让"先判什么"的顺序固定在领域层，不随调用点漂移。
3. **可见性过滤**：谁问的、在哪个会话问的、是不是教她的人——三件事凑齐才能决定
   一条知识能不能被用出来。这是今天"私聊会背、群里现编"的直接补丁。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import structlog

from nexus.modules.conversation.application.ports import AgentKnowledgeStore, FactRecorder
from nexus.modules.conversation.domain.knowledge import (
    Consent,
    KnowledgeEntry,
    KnowledgeKind,
    LockState,
    TeachingIntent,
    body_before_instruction,
    body_of,
    classify_sensitivity,
    decide_lock,
    detect_teaching,
    kind_of,
    render_knowledge,
    require_body,
    teaching_fact,
    topic_of,
    visible,
)

_log = structlog.get_logger(__name__)

#: 问"她记不记得/背一下"的措辞。命中才走**逐字返回**，否则她只需要"知道有这回事"。
#:
#: ``语录 / 来一段 / 整段 / 全文 / 开头`` 是 2026-11-17 真机上真正用到的说法
#: （「来一段十分正能量的仙尊语录」「背那一段，历经九十四次劫开头的」）。
#: 漏一个的后果很具体：她既不会去查记忆，也没有"我没有这段"的约束，于是**现编**。
#:
#: ``背会 / 会背 / 记全 / 这段`` 是 21:44 补的：「我教你的这段背会了吗」当时
#: **一个标记都没命中**，于是这条消息既没查记忆也没约束，她只能照着历史里
#: 自己说过的话答"背不全"——而原文明明就在库里。
_RECITE_MARKERS = (
    "背一下",
    "背一遍",
    "背背",
    "背一段",
    "背那",
    "背会",
    "会背",
    "背得出",
    "来一段",
    "念一遍",
    "念一下",
    "原话",
    "原文",
    "一字不差",
    "怎么说的",
    "那段",
    "那一段",
    "这段",
    "整段",
    "全文",
    "开头",
    "语录",
    "记全",
    "记得住",
    "还记得",
    "还记得吗",
    "说出来",
)

#: **一字都没有**时的约束。不写这段，模型会把别处听来的句子当成"她要的那段"——
#: 2026-11-17 13:35 就是这么现编出「世人皆求光，我便求光」的。
_NO_SOURCE_BLOCK = (
    "## 你没有的东西\n"
    "你手上**没有**能对上的原文，一句都没有。\n"
    "- 不许现编，不许把别处听过的句子当成它，也不许自己续写。\n"
    "- 直说记不清了、只记得大概是个什么意思，让他把那几行再发一遍。\n"
    "- 不要解释你为什么没有（别提升上下文、记录、存档这类词）。"
)

#: 有，但这场合不能说。分寸（D2）挡住的东西**不许假装知道**，也不许说"我删了"。
_BLOCKED_BLOCK = (
    "## 这条你现在不能说\n"
    "这段内容你记得，但它不该在这个场合说出来。\n"
    "- 别复述、别透露细节，也别解释是为什么。\n"
    "- 一句「这个我不太方便说，私下问我」就够。"
)


@dataclass(frozen=True)
class KnowledgeConfig:
    enabled: bool = False
    """默认关。授知链路是新链路，先能一键回退到"她只有上下文"。"""

    pending_ttl_seconds: int = 180
    """「我教你一段话」到正文之间允许隔多久。太短会接不上（对方在打字），
    太长会把半小时后的另一条长消息误当正文。"""

    match_limit: int = 5
    render_limit: int = 3


class KnowledgeService:
    def __init__(
        self,
        store: AgentKnowledgeStore,
        *,
        agent_id: str,
        forbidden: Callable[[str], bool],
        config: KnowledgeConfig | None = None,
        facts: FactRecorder | None = None,
    ) -> None:
        self._store = store
        self._agent_id = agent_id
        self._forbidden = forbidden
        #: 非 ``None`` 时，"记住我永劫不式的段位 + 我是龙王大人"这类教学会**同时**落成事实（F4）。
        self._facts = facts
        self._config = config or KnowledgeConfig()
        self._pending: dict[str, tuple[KnowledgeKind, datetime]] = {}

    async def learn(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        conversation_id: str,
        sender_channel_user_id: str,
        message_id: str,
        text: str,
        now: datetime,
        quoted: str = "",
    ) -> KnowledgeEntry | None:
        """识别并记下"她在教她"。返回落库的那条，没有教学意图时返回 ``None``。

        ``quoted`` 是这条消息引用的那段内容。**它是教学正文的合法来源**：
        真机上用户就是"引用一段诗 + 你给我记住吗"这么教的；不看引用的话
        正文为空，教了个空气。

        **失败不抛异常**：授知是增强项，写不进去最多"她没记住"，不该让她因此不回消息。
        """
        if not self._config.enabled:
            return None
        intent = detect_teaching(text)
        if intent is not None and intent.pending and quoted.strip():
            # 「你给我记住吗」+ 被引用的那段话：教的就是那段话。
            # 但引用内容**可能自带指令尾行**（对方引用自己那条"诗 + 记住这段"再问
            # "背会了吗"），不剥掉她会连那句指令一起背出来。
            body = body_before_instruction(quoted.strip()) or quoted.strip()
            intent = TeachingIntent(kind=intent.kind, body=body, topic=topic_of(body, intent.kind))
        if intent is None:
            intent = self._take_pending(conversation_id, text, now)
            if intent is None:
                return None
        if intent.pending:
            self._pending[conversation_id] = (intent.kind, now)
            return None
        try:
            body = require_body(intent.body)
        except Exception:
            return None
        sensitivity, source = classify_sensitivity(
            body, intent.kind, forbidden=self._forbidden(body)
        )
        lock_state, consent = decide_lock(sensitivity, Consent.PENDING)
        version = await self._next_version(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            topic=intent.topic,
        )
        entry = KnowledgeEntry(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            agent_id=self._agent_id,
            knowledge_id=str(uuid.uuid4()),
            topic=intent.topic,
            kind=intent.kind,
            body=body,
            sensitivity=sensitivity,
            sensitivity_source=source,
            lock_state=lock_state,
            consent=consent,
            taught_by=sender_channel_user_id,
            source_message_id=message_id,
            source_conversation_id=conversation_id,
            version=version,
            valid_from=now,
        )
        try:
            await self._store.supersede_and_add(entry)
        except Exception as exc:
            _log.warning("knowledge.learn_failed", topic=entry.topic, error_type=type(exc).__name__)
            return None
        _log.info(
            "knowledge.learned",
            topic=entry.topic,
            kind=entry.kind.value,
            sensitivity=entry.sensitivity.value,
            lock=entry.lock_state.value,
            version=entry.version,
        )
        return entry

    async def learn_batch(
        self,
        *,
        tenant_id: str,
        channel_type: str = "",
        channel_instance_id: str,
        conversation_id: str,
        sender_channel_user_id: str,
        messages: Sequence[tuple[str, str, str]],
        now: datetime,
    ) -> KnowledgeEntry | None:
        """一轮里的多条消息一起看：**正文和指令常常是分开发的**。

        2026-11-17 22:00 真机（这是用户第三次抱怨"记不住"）：
        ```
        13:56:27  因为困难多壮志，不教红尘惑坚心。
                  今身暂且栖草头，他日狂歌踏山河。      ← 正文，没有指令词
        13:56:33  这段记好了                            ← 指令，没有正文
        13:56:39  是仙尊励志的语录                      ← 补充说明
        ```
        三条各自单独看都"不是教学"，于是四行诗一条都没进库，而她还回了一句
        "记牢了"。所以必须整批看：找到指令句，再回头取它前面最近的那条正文。

        ``messages`` 是 ``(message_id, text, quoted)`` 三元组，按时间顺序。
        """
        if not self._config.enabled:
            return None
        entries = [(mid, text, quoted) for mid, text, quoted in messages]
        for message_id, text, quoted in entries:
            entry = await self.learn(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                conversation_id=conversation_id,
                sender_channel_user_id=sender_channel_user_id,
                message_id=message_id,
                text=text,
                now=now,
                quoted=quoted,
            )
            if entry is not None:
                await self._record_fact(
                    entry,
                    tenant_id=tenant_id,
                    channel_type=channel_type,
                    channel_instance_id=channel_instance_id,
                    conversation_id=conversation_id,
                    sender_channel_user_id=sender_channel_user_id,
                    message_id=message_id,
                    now=now,
                )
                # G5：成功落库就清掉待配对标记。不清的话下一条提问会被
                # 当成"要背的正文"存进去（实测 11 字的问句被存成了 fact）。
                self._pending.pop(conversation_id, None)
                return entry
        # 一条都没成：检查是不是"正文 + 指令"分开发的。
        for index, (_message_id, text, _) in enumerate(entries):
            if _instruction_only(text) is None:
                continue
            for back in range(index - 1, -1, -1):
                candidate_id, candidate, candidate_quoted = entries[back]
                body = candidate.strip() or candidate_quoted.strip()
                # 太短的不是正文（"嗯""好的"）；已经有自己指令的那条也不当正文。
                if len(body) < 10 or detect_teaching(candidate) is not None:
                    continue
                paired = await self.learn(
                    tenant_id=tenant_id,
                    channel_instance_id=channel_instance_id,
                    conversation_id=conversation_id,
                    sender_channel_user_id=sender_channel_user_id,
                    message_id=candidate_id,
                    text=f"{body}\n{text}",
                    now=now,
                )
                if paired is not None:
                    await self._record_fact(
                        paired,
                        tenant_id=tenant_id,
                        channel_type=channel_type,
                        channel_instance_id=channel_instance_id,
                        conversation_id=conversation_id,
                        sender_channel_user_id=sender_channel_user_id,
                        message_id=candidate_id,
                        now=now,
                        instruction=text,
                    )
                # 一样要清：对配路径没走 `learn()` 的成功分支。
                self._pending.pop(conversation_id, None)
                return paired
        return None

    async def _record_fact(
        self,
        entry: KnowledgeEntry,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        conversation_id: str,
        sender_channel_user_id: str,
        message_id: str,
        now: datetime,
        instruction: str = "",
    ) -> None:
        """教学内容能映射成事务事实时，一并写进画像（F4）。

        只认能确定的：指令里必须明说了哪个游戏和要记哪一类事实。
        拿不准就不记——猜错一个游戏名比不记更糟（真机上"榴莲"就被拼成了"刘炼"）。
        失败不抛异常：授知已经成功，事实落库是增强项。
        """
        if self._facts is None:
            return
        intent = teaching_fact(instruction or "记住这个", entry.body)
        if intent is None:
            return
        try:
            await self._facts.record_fact(
                tenant_id=tenant_id,
                channel_type=channel_type,
                channel_instance_id=channel_instance_id,
                channel_user_id=sender_channel_user_id,
                conversation_id=conversation_id,
                predicate=intent.predicate,
                scope=intent.scope,
                value=intent.value,
                at=now,
                source_message_id=message_id,
            )
        except Exception as exc:  # pragma: no cover - 增强项兜底
            _log.warning("knowledge.fact_record_failed", error_type=type(exc).__name__)

    async def block(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        conversation_id: str,
        sender_channel_user_id: str,
        text: str,
        direct: bool,
        limit: int | None = None,
    ) -> str:
        """把"此刻她能用出来的知识"拼成 Prompt 的一段。

        背诵请求优先：命中就直接给出原文，并明确写"一字不差"。这是把
        "她会不会编"从概率问题变成不可能事件的唯一可靠办法——今天 11:35 的
        「不是怕了，是懂了」就是她知道个开头、后面全部现编。
        """
        if not self._config.enabled:
            return ""
        entries = await self.matching(
            tenant_id=tenant_id,
            channel_instance_id=channel_instance_id,
            text=text,
        )
        if not entries and asks_to_recite(text):
            # 她问「那段你还记得吗」时**不会复述标题**——真机上就是「开头是什么」。
            # 这时按话题匹配必然落空，退一步用"最近学到的"兜底，仍受分寸与条数限制。
            entries = await self._recent(
                tenant_id=tenant_id, channel_instance_id=channel_instance_id
            )
        usable = [
            entry
            for entry in entries
            if visible(
                entry,
                direct=direct,
                same_conversation=entry.source_conversation_id == conversation_id,
                asker_is_teacher=entry.taught_by == sender_channel_user_id,
            ).usable
        ]
        recite = asks_to_recite(text)
        if not usable:
            if entries:
                # 有这段，但分寸挡住了。不许假装知道，也不许说"我删了"。
                return _BLOCKED_BLOCK
            # 一句都对不上：这句话在索取原文，就明说没有，**禁止现编**。
            return _NO_SOURCE_BLOCK if recite else ""
        if recite:
            quoted = [entry for entry in usable if entry.verbatim]
            if quoted:
                # 只给她**最相关那一段**。实测渲染两条时，她会把两段拼成一段
                # 背出来（"弃此残躯换清风"后面直接接上另一条语录），
                # 而用户只问了其中一段。
                usable = quoted[:1]
        return render_knowledge(usable[: limit or self._config.render_limit])

    async def matching(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        text: str,
    ) -> Sequence[KnowledgeEntry]:
        try:
            return await self._store.matching(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                agent_id=self._agent_id,
                text=text,
                limit=self._config.match_limit,
            )
        except Exception as exc:
            _log.warning("knowledge.match_failed", error_type=type(exc).__name__)
            return ()

    async def _recent(
        self, *, tenant_id: str, channel_instance_id: str
    ) -> Sequence[KnowledgeEntry]:
        try:
            return await self._store.active(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                agent_id=self._agent_id,
                limit=self._config.render_limit,
            )
        except Exception as exc:
            _log.warning("knowledge.recent_failed", error_type=type(exc).__name__)
            return ()

    async def grant(self, *, knowledge_id: str) -> None:
        await self._store.set_lock(
            knowledge_id=knowledge_id, lock_state=LockState.OPEN, consent=Consent.GRANTED
        )

    async def deny(self, *, knowledge_id: str) -> None:
        await self._store.set_lock(
            knowledge_id=knowledge_id, lock_state=LockState.LOCKED, consent=Consent.DENIED
        )

    async def forget(self, *, tenant_id: str, source_message_id: str) -> int:
        return await self._store.forget_by_source(
            tenant_id=tenant_id, source_message_id=source_message_id
        )

    # ── 内部 ────────────────────────────────────────────────���────────────────

    def _take_pending(
        self, conversation_id: str, text: str, now: datetime
    ) -> TeachingIntent | None:
        pending = self._pending.get(conversation_id)
        if pending is None:
            return None
        kind, recorded_at = pending
        if now - recorded_at > timedelta(seconds=self._config.pending_ttl_seconds):
            self._pending.pop(conversation_id, None)
            return None
        body = (text or "").strip()
        # 太短的不当正文（"嗯""好的"），否则会把一句应答存成"要背的东西"。
        if len(body) < 10:
            return None
        # G5：**提问不是要背的东西**。"你还记得那段吗？"被当成正文存进去之后，
        # 她就会把自己的问题当知识背出来。
        if _looks_like_question(body):
            return None
        self._pending.pop(conversation_id, None)
        return TeachingIntent(kind=kind, body=body, topic=topic_of(body, kind))

    async def _next_version(self, *, tenant_id: str, channel_instance_id: str, topic: str) -> int:
        try:
            existing = await self._store.active(
                tenant_id=tenant_id,
                channel_instance_id=channel_instance_id,
                agent_id=self._agent_id,
                limit=200,
            )
        except Exception:
            return 1
        for entry in existing:
            if entry.topic == topic:
                return entry.version + 1
        return 1


def asks_to_recite(text: str) -> bool:
    return any(marker in (text or "") for marker in _RECITE_MARKERS)


#: 问句的句尾标记。只看句尾、不看开头："哪有什么岁月静好"这种正文开头
#: 就是疑问词，按开头判会把好句子当成问题打掉。
_QUESTION_TAILS = (
    "？",
    "?",
    "吗",
    "呢",
    "什么",
    "怎么",
    "怎么样",
    "行不行",
    "对不对",
    "是不是",
)


def _looks_like_question(text: str) -> bool:
    """这句话是在问她，还是在给她东西背？

    宁可漏判：把一句正文当成问题打掉，用户看到的是"她又没学会"；
    而把一句问题当正文存进去，她会把自己的问题当知识背出来。
    两边都有代价，所以只看句尾标记。
    """
    body = (text or "").strip()
    if not body:
        return False
    return body.endswith(_QUESTION_TAILS)


def _instruction_only(text: str) -> KnowledgeKind | None:
    """这句话是"只有指令、没有正文"吗（如「这段记好了」）。

    返回知识类型；不是纯指令则返回 ``None``。批内配对靠它找锚点：
    锚点到之后回头取它前面最近的那条正文。
    """
    cleaned = (text or "").strip()
    if not cleaned or len(cleaned) > 40:
        return None
    kind = kind_of(cleaned)
    if kind is None or body_of(cleaned):
        return None
    return kind
