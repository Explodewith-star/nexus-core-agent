"""记忆抽取：从对话里抽出「关于说话人自己的事实」。

流水线（对应设计文档 §8.2 的 Observe → … → Store）：

```text
消息 + 最近对话 + 已有事实
  → LLM 产出候选（只能是候选，不能是事实）
  → 谓词校验（必须在受控词表内，模型不能自由发明）
  → 隐私黑名单（手机号/证件号/地址… 直接丢弃，连候选表都不进）
  → 原文定位（引文必须逐字出现在当前 source_message_id，且不是引用内容）
  → MemoryValidator（信任等级 / 自我指代 / 否定 / 敏感性 / 来源）
  → 落 memory_candidates（含被拒的，供回答"为什么没记住"）
  → 通过的写入 fact_records（标量替换、集合并集）
```

**只看「说话人说自己」**。第三人称陈述（"老王服务器炸了"）要么是 L4 需要人工
确认，要么是转述，V1 没有审核队列，所以抽取器把主语锁死成说话人本人。
``MemoryValidator`` 的 ``SELF_STATEMENT_MISMATCH`` 是第二道闸。

**失败不影响回复**：抽取是增强项，任何异常都吞掉并记日志。回复链路在抽取
之前就已经落库并投递了。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

import structlog

from nexus.modules.knowledge.application.ports import (
    FactRepository,
    IdentityResolver,
    MemoryCandidateRepository,
    MemoryCandidateWrite,
    ObservationCommitStatus,
)
from nexus.modules.knowledge.domain.facts import FactLedger, FactRecord, FactStatus
from nexus.modules.knowledge.domain.memory import MemoryCandidate, SourceKind, TrustLevel
from nexus.modules.knowledge.domain.taxonomy import (
    Predicate,
    ValueKind,
    contains_forbidden,
    normalize_scope,
    parse_predicate,
    predicate_menu,
    redact,
    require_predicate,
    scope_required,
    value_kind,
)
from nexus.modules.knowledge.domain.validation import (
    MemoryValidator,
    ValidationReason,
    ValidationResult,
    ValidationStatus,
)
from nexus.shared.application.content import semantic_text
from nexus.shared.application.llm import (
    LlmCallError,
    LlmMessage,
    LlmProvider,
    LlmRequest,
    LlmRole,
)
from nexus.shared.domain.sensitivity import Sensitivity

LOGGER = structlog.get_logger(__name__)

_QUOTE_PAIRS = {'"': '"', "'": "'", "“": "”", "‘": "’", "「": "」", "『": "』"}
_EPISODE_CORRECTION = re.compile(
    r"说着玩|开玩笑|随口说|没这回事|不是真的|"
    r"(?:之前|刚才|先前|前面).{0,16}(?:说|提到).{0,32}(?:取消|作废|不算|说错|玩笑)|"
    r"(?:计划|安排|约定).{0,12}(?:取消|作废)|(?:取消|作废).{0,12}(?:计划|安排|约定)"
)

SYSTEM_PROMPT = """你在维护一份「关于聊天对象的基本印象」，用于之后聊天时更自然。

只做一件事：从对话里找出**对方明确说出的、关于他自己**的稳定信息。

严格要求：
1. 只从「当前消息原文」抽对方亲口说的内容。背景历史只用于理解，绝不能作为证据。
   别人说他、助手说的话、模型推测和玩笑一律不要。
2. 只抽有长期价值的。当下的情绪、当天天气、一次性的客套，不要。
3. 宁可少抽，也不要乱抽。没有合适的就返回空数组。
4. 不要抽联系方式、证件号、住址、精确生日、密码、密钥等隐私信息。
5. 每个候选必须提供「当前消息原文」中逐字连续出现的短引文；不能改写、拼接或引用背景历史。
6. 只记录说话人明确表达的本人信息。引文必须能看出是说话人本人，不要把亲友的事记到说话人名下。
7. value 用简短中文短语，不要整句照抄原话。
8. 对先前经历/计划的取消、纠正、撤回不是新的稳定事实；不要将其抽成偏好或计划。

谓词只能取下面这些（scalar 表示替换旧值，set 表示与已有值合并）：
{menu}

输出 JSON：
{{"candidates": [{{"predicate": "...", "value": "...",
  "snippet": "当前消息中的逐字原文", "confidence": 0.9}}]}}
"""


@dataclass(frozen=True, kw_only=True)
class ObservationRequest:
    """一次"读到的对话"及唯一允许作为事实证据的源消息。"""

    tenant_id: str
    channel_type: str
    channel_instance_id: str
    channel_user_id: str
    conversation_id: str
    source_message_id: str
    text: str
    occurred_at: datetime
    workspace_id: str | None = None
    history: str = ""
    """最近对话渲染结果（与回复用的是同一份），为空则只用本条消息。"""
    display_name: str | None = None


@dataclass(frozen=True, kw_only=True)
class ExtractionOutcome:
    candidates: int = 0
    accepted: int = 0
    needs_review: int = 0
    rejected: int = 0
    """隐私拦截 + 验证拒绝，合计。"""
    facts_written: int = 0
    """实际写入的事实行数（含被 supersede 的旧行）。"""
    error: str | None = None
    source_blocked: bool = False
    """来源已纠正或遗忘，是有意跳过而不是需要重试的错误。"""


@dataclass(frozen=True, kw_only=True)
class _RawCandidate:
    predicate: Predicate
    value: str
    snippet: str
    confidence: float
    #: 领域内的具体对象（游戏名 / 生活领域）。游戏类谓词必填。
    scope: str = ""


class MemoryExtractor:
    """抽取用例。无状态（唯一的外部输入是 LLM 与消息本身）。"""

    def __init__(
        self,
        *,
        llm: LlmProvider,
        identity: IdentityResolver,
        facts: FactRepository,
        candidates: MemoryCandidateRepository,
        validator: MemoryValidator | None = None,
        model: str = "deepseek-flash",
        scoped_names: bool = False,
    ) -> None:
        self._llm = llm
        self._scoped_names = scoped_names
        self._identity = identity
        self._facts = facts
        self._candidates = candidates
        self._validator = validator or MemoryValidator()
        self._model = model

    async def observe(self, request: ObservationRequest) -> ExtractionOutcome:
        body = semantic_text(request.text)
        if not body:
            LOGGER.info(
                "memory.source_rejected",
                message_id=request.source_message_id,
                reason_code="no_semantic_text",
            )
            return ExtractionOutcome()
        request = replace(request, text=body)
        try:
            identity_id = await self._identity.resolve(
                tenant_id=request.tenant_id,
                channel_type=request.channel_type,
                channel_instance_id=request.channel_instance_id,
                channel_user_id=request.channel_user_id,
                seen_at=request.occurred_at,
                display_name=request.display_name,
            )
        except Exception as exc:
            LOGGER.warning("memory.identity_failed", error=str(exc))
            return ExtractionOutcome(error="identity_failed")

        try:
            if await self._facts.source_invalidated(
                tenant_id=request.tenant_id,
                source_message_id=request.source_message_id,
            ):
                LOGGER.info(
                    "memory.source_replay_blocked",
                    message_id=request.source_message_id,
                    reason_code="source_invalidated",
                )
                return ExtractionOutcome(source_blocked=True)
            correction_message = await self._facts.is_correction_message(
                tenant_id=request.tenant_id, message_id=request.source_message_id
            )
        except Exception as exc:
            LOGGER.warning("memory.source_state_failed", error=str(exc))
            return ExtractionOutcome(error="source_state_failed")

        if _is_episode_correction(body) and not correction_message:
            LOGGER.info(
                "memory.correction_source_skipped",
                message_id=request.source_message_id,
                reason_code="episode_correction",
            )
            return ExtractionOutcome()

        try:
            ledger = await self._facts.load_ledger(
                tenant_id=request.tenant_id, subject_identity_id=identity_id
            )
        except Exception as exc:
            LOGGER.warning("memory.ledger_failed", error=str(exc))
            return ExtractionOutcome(error="ledger_failed")

        known = tuple(fact for fact in ledger.facts if fact.source_message_id is not None)
        raw = await self._extract(request, known)
        if raw is None:
            return ExtractionOutcome(error="llm_failed")
        if not raw:
            return ExtractionOutcome()

        return await self._persist(request, identity_id, ledger, dedupe_for_apply(raw))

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
        replaces_fact_id: str | None = None,
    ) -> bool:
        """把一条**已经判定好的**事务事实写进账本（F4）。

        为什么不走模型抽取："需要你记住我永劫无间的段位" + "我是高贵的龙王大人"
        是两条消息，抽取器看任一条都抽不出完整事实（2026-11-17 14:12 就这么丢的）。
        教学路径拿到成对的（指令 + 正文）之后，就应该把结果交给这里落库。

        仍然走全部现有闸门：受控词表、L2 信任等级、敏感度、来源防复活。
        任何一步不通过就返回 ``False``，不报错——授知是增强项。
        """
        try:
            predicate_value = require_predicate(predicate)
            identity_id = await self._identity.resolve(
                tenant_id=tenant_id,
                channel_type=channel_type,
                channel_instance_id=channel_instance_id,
                channel_user_id=channel_user_id,
                seen_at=at,
                display_name=None,
            )
            ledger = await self._facts.load_ledger(
                tenant_id=tenant_id, subject_identity_id=identity_id
            )
            candidate = MemoryCandidate(
                candidate_id=_candidate_id(
                    identity_id,
                    predicate_value,
                    source_message_id,
                    value,
                    f"{scope}\u0000{value}",
                ),
                subject_identity_id=identity_id,
                predicate=predicate_value.value,
                scope=scope,
                value=value,
                source_kind=SourceKind.MESSAGE,
                trust_level=TrustLevel.L2_SELF_STATEMENT,
                occurred_at=at,
                source_message_id=source_message_id,
                source_ref=conversation_id,
                text_snippet=evidence_text,
                stated_by_identity_id=identity_id,
            )
            validation = self._validator.validate(candidate)
            if not validation.accepted:
                LOGGER.info(
                    "memory.taught_fact_rejected",
                    predicate=predicate_value.value,
                    reasons=len(validation.reasons),
                )
                return False
            if replaces_fact_id is None:
                updated, changed = _apply(
                    ledger, identity_id=identity_id, candidate=candidate, confidence=1.0, at=at
                )
            else:
                target = next(
                    (fact for fact in ledger.facts if fact.fact_id == replaces_fact_id), None
                )
                if target is None or target.key != (
                    identity_id,
                    candidate.predicate,
                    candidate.scope,
                ):
                    return False
                if target.status is FactStatus.RETRACTED:
                    return any(
                        fact.status is FactStatus.ACTIVE
                        and fact.source_candidate_id == candidate.candidate_id
                        for fact in ledger.facts
                    )
                if target.source_message_id is None or target.status is not FactStatus.ACTIVE:
                    return False
                if target.value.strip().lower() == candidate.value.strip().lower():
                    return True
                replacement_at = max(at, target.valid_from + timedelta(microseconds=1))
                updated = ledger.retract(target.fact_id, at=replacement_at)
                replacement = FactRecord(
                    fact_id=_fact_id(
                        identity_id,
                        candidate.predicate,
                        replacement_at,
                        f"{scope}\u0000{candidate.value}",
                    ),
                    subject_identity_id=identity_id,
                    predicate=candidate.predicate,
                    scope=scope,
                    value=candidate.value,
                    status=FactStatus.ACTIVE,
                    valid_from=replacement_at,
                    source_candidate_id=candidate.candidate_id,
                    source_message_id=source_message_id,
                    sensitivity=candidate.sensitivity,
                )
                updated = updated.publish(replacement)
                retired = next(fact for fact in updated.facts if fact.fact_id == target.fact_id)
                changed = (retired, replacement)
            if not changed:
                return False
            status = await self._candidates.commit_observation(
                tenant_id=tenant_id,
                workspace_id=None,
                subject_identity_id=identity_id,
                source_message_id=source_message_id,
                expected_ledger=ledger,
                records=tuple(record for record in changed),
                candidates=(
                    MemoryCandidateWrite(
                        candidate=candidate,
                        validation=validation,
                        resulting_fact_id=_fresh_fact_id(
                            updated, changed, identity_id, candidate.predicate, candidate.scope
                        ),
                    ),
                ),
                validated_at=at,
            )
            if raise_on_failure and status is ObservationCommitStatus.LEDGER_CHANGED:
                raise RuntimeError("Teaching fact ledger changed before commit")
            if status is not ObservationCommitStatus.COMMITTED:
                LOGGER.warning("memory.taught_fact_not_committed", status=str(status))
                return False
            return True
        except Exception as exc:  # pragma: no cover - 授知不得拖垮回复
            if raise_on_failure:
                raise
            LOGGER.warning("memory.taught_fact_failed", error_type=type(exc).__name__)
            return False

    async def invalidate_source(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        source_message_id: str,
        correction_message_id: str | None,
        reason_code: str,
        at: datetime,
    ) -> int:
        """Invalidate only facts with this exact source and leave a replay fence."""
        return await self._facts.invalidate_source(
            tenant_id=tenant_id,
            subject_identity_id=subject_identity_id,
            source_message_id=source_message_id,
            correction_message_id=correction_message_id,
            reason_code=reason_code,
            at=at,
        )

    async def _extract(
        self, request: ObservationRequest, known: Sequence[FactRecord]
    ) -> list[_RawCandidate] | None:
        prompt = LlmRequest(
            model=self._model,
            messages=(
                LlmMessage(
                    role=LlmRole.SYSTEM,
                    content=SYSTEM_PROMPT.format(menu=predicate_menu()),
                ),
                LlmMessage(role=LlmRole.USER, content=_user_message(request, known)),
            ),
            temperature=0.0,
            json_mode=True,
        )
        try:
            response = await self._llm.complete(prompt)
        except LlmCallError as exc:
            LOGGER.warning("memory.llm_failed", error=str(exc))
            return None
        return _parse_candidates(response.text)

    async def _persist(
        self,
        request: ObservationRequest,
        identity_id: str,
        ledger: FactLedger,
        raw: Sequence[_RawCandidate],
    ) -> ExtractionOutcome:
        accepted = needs_review = rejected = 0
        dirty: dict[str, FactRecord] = {}
        expected_ledger = ledger
        pending: list[MemoryCandidateWrite] = []

        for item in raw:
            if self._scoped_names and item.predicate is Predicate.NICKNAME:
                LOGGER.info("memory.scoped_name_deferred", message_id=request.source_message_id)
                rejected += 1
                continue
            source_matches = _is_unquoted_source_quote(request.text, item.snippet)
            candidate = _to_candidate(
                request,
                identity_id,
                item,
                text_snippet=item.snippet if source_matches else "",
            )

            # 敏感内容进值里才拒绝整条；原文只打码——一句话里顺带提了手机号
            # 不该连带丢掉"我喜欢摄影"，但手机号也绝不能写进库。
            if contains_forbidden(candidate.value):
                rejected += 1
                continue

            validation = (
                ValidationResult(
                    status=ValidationStatus.REJECTED,
                    reasons=(ValidationReason.SOURCE_EVIDENCE_MISMATCH,),
                )
                if not source_matches
                else self._validator.validate(candidate)
            )
            fact_id: str | None = None
            if validation.accepted:
                ledger, changed = _apply(
                    ledger,
                    identity_id=identity_id,
                    candidate=candidate,
                    confidence=item.confidence,
                    at=request.occurred_at,
                )
                dirty.update({record.fact_id: record for record in changed})
                fact_id = _fresh_fact_id(
                    ledger, changed, identity_id, candidate.predicate, candidate.scope
                )
                accepted += 1
            elif validation.status is ValidationStatus.NEEDS_REVIEW:
                needs_review += 1
            else:
                rejected += 1

            pending.append(
                MemoryCandidateWrite(
                    candidate=candidate,
                    validation=validation,
                    resulting_fact_id=fact_id,
                )
            )

        if pending:
            status = await self._candidates.commit_observation(
                tenant_id=request.tenant_id,
                workspace_id=request.workspace_id,
                subject_identity_id=identity_id,
                source_message_id=request.source_message_id,
                expected_ledger=expected_ledger,
                records=tuple(dirty.values()),
                candidates=pending,
                validated_at=request.occurred_at,
            )
            if status is ObservationCommitStatus.SOURCE_INVALIDATED:
                LOGGER.info(
                    "memory.source_replay_blocked",
                    message_id=request.source_message_id,
                    reason_code="source_invalidated",
                )
                return ExtractionOutcome(source_blocked=True)
            if status is ObservationCommitStatus.LEDGER_CHANGED:
                LOGGER.warning(
                    "memory.ledger_changed",
                    message_id=request.source_message_id,
                )
                return ExtractionOutcome(error="ledger_changed")
            if status is not ObservationCommitStatus.COMMITTED:
                raise ValueError(f"Unknown observation commit status: {status}")

        LOGGER.info(
            "memory.extracted",
            conversation_id=request.conversation_id,
            candidates=len(raw),
            accepted=accepted,
            needs_review=needs_review,
            rejected=rejected,
            facts_written=len(dirty),
        )
        return ExtractionOutcome(
            candidates=len(raw),
            accepted=accepted,
            needs_review=needs_review,
            rejected=rejected,
            facts_written=len(dirty),
        )


def _apply(
    ledger: FactLedger,
    *,
    identity_id: str,
    candidate: MemoryCandidate,
    confidence: float,
    at: datetime,
) -> tuple[FactLedger, Sequence[FactRecord]]:
    """把一条通过验证的候选落到账本上，返回（新账本，需要写库的行）。

    **两种语义，键都是三级的（主语 → 谓词 → scope）**：

    * **标量**（段位、城市）：值变了就 supersede，没变什么都不做；
    * **集合**（招式、爱好）：**每个值各自一行**。同值已存在就什么都不做，
      异值则 **直接 publish 新行**，不碰兄弟行。以前这里是"并集成一个字符串再
      supersede"，拼起来就拆不开；现在删一个值只需给那一行打 `valid_to`。

    "没变就什么都不做"很重要：否则同一条消息被重复抽取会堆出一串内容
    相同的版本链，历史视图变成噪音。
    """
    predicate = candidate.predicate
    scope = candidate.scope
    is_set = value_kind(Predicate(predicate)) is ValueKind.SET

    if is_set:
        existing = ledger.active_all(identity_id, predicate, scope)
        wanted = candidate.value.strip().lower()
        if any(fact.value.strip().lower() == wanted for fact in existing):
            return ledger, ()
        # G6：同一（谓词 + scope）下，**新值包含旧值**时把旧行退役。
        #
        # "油条" 与 "油条泡胡辣汤" 在真机上是同一件事的两个说法，同时 ACTIVE
        # 会让画像看起来像在数清单（实测同一件事存了四条）。
        # 只在新值更具体时才退役：反过来（新值是旧值的子串）不能把信息弄少。
        redundant = [
            fact
            for fact in existing
            if fact.value.strip()
            and fact.value.strip().lower() in wanted
            and fact.value.strip().lower() != wanted
        ]
        fresh_id = _fact_id(identity_id, predicate, at, f"{scope}\u0000{candidate.value}")
        retired: tuple[FactRecord, ...] = ()
        if redundant:
            retired_ids = {fact.fact_id for fact in redundant}
            ledger = ledger.retire(list(retired_ids), at=at, superseded_by=fresh_id)
            # 退役行也必须返回给调用方——只返回新行的话，
            # 旧行在内存里已经被标记，库里还是 ACTIVE。
            retired = tuple(fact for fact in ledger.facts if fact.fact_id in retired_ids)
        fresh = FactRecord(
            fact_id=_fact_id(identity_id, predicate, at, f"{scope}\u0000{candidate.value}"),
            subject_identity_id=identity_id,
            predicate=predicate,
            scope=scope,
            value=candidate.value,
            status=FactStatus.ACTIVE,
            valid_from=at,
            source_candidate_id=candidate.candidate_id,
            source_message_id=candidate.source_message_id,
            sensitivity=candidate.sensitivity,
            confidence=confidence,
        )
        return ledger.publish(fresh), (*retired, fresh)

    current = ledger.active(identity_id, predicate, scope)
    if current is None:
        fresh = FactRecord(
            fact_id=_fact_id(identity_id, predicate, at, f"{scope}\u0000{candidate.value}"),
            subject_identity_id=identity_id,
            predicate=predicate,
            scope=scope,
            value=candidate.value,
            status=FactStatus.ACTIVE,
            valid_from=at,
            source_candidate_id=candidate.candidate_id,
            source_message_id=candidate.source_message_id,
            sensitivity=candidate.sensitivity,
            confidence=confidence,
        )
        return ledger.publish(fresh), (fresh,)

    if current.value == candidate.value:
        return ledger, ()

    # 微信 create_time 只到秒，同一秒内改口很常见；不推 1 秒会被"有效期不得为零长"拒绝。
    effective_at = max(at, current.valid_from + timedelta(seconds=1))
    new_fact_id = _fact_id(identity_id, predicate, effective_at, f"{scope}\u0000{candidate.value}")

    updated = ledger.supersede(
        new_fact_id=new_fact_id,
        subject_identity_id=identity_id,
        predicate=predicate,
        scope=scope,
        value=candidate.value,
        effective_at=effective_at,
        source_candidate_id=candidate.candidate_id,
        source_message_id=candidate.source_message_id,
        sensitivity=candidate.sensitivity,
        confidence=confidence,
    )
    changed = tuple(
        record for record in updated.facts if record.fact_id in {new_fact_id, current.fact_id}
    )
    return updated, changed


def _fresh_fact_id(
    ledger: FactLedger,
    changed: Sequence[FactRecord],
    identity_id: str,
    predicate: str,
    scope: str,
) -> str | None:
    """刚落库的那一行的 id。

    必须从 ``changed`` 里取：集合型谓词现在可以有多行 ACTIVE，
    用 ``ledger.active(...)`` 取的是"第一行"，很可能不是刚写进去的那一行。
    """
    for record in changed:
        if record.is_active and record.predicate == predicate and record.scope == scope:
            return record.fact_id
    fallback = ledger.active(identity_id, predicate, scope)
    return None if fallback is None else fallback.fact_id


# ---------------------------------------------------------------------- 内部


def dedupe_for_apply(items: Sequence[_RawCandidate]) -> list[_RawCandidate]:
    """把一次观察里同一（谓词 + scope）的候选先收敛。

    **两种语义必须分开，这是 `刘练` 能被删掉的前提**：

    * **标量谓词**（城市、段位）：两个值本身有歧义，取置信度最高的那条，
      第二条走 supersede；
    * **集合谓词**（招式、爱好）：各自**独立成行**，不合并。以前这里用
      ``merge_values`` 拼成一个字符串，拼起来就再也拆不开——用户说三次"不是刘练"
      也删不掉。去重只按（键 + 值），不按键。

    保持模型给出的首次出现顺序，让结果可预期、可复现。
    """
    order: list[tuple[Predicate, str]] = []
    scalars: dict[tuple[Predicate, str], _RawCandidate] = {}
    sets: dict[tuple[Predicate, str], list[_RawCandidate]] = {}

    for item in items:
        key = (item.predicate, item.scope)
        if key not in order:
            order.append(key)
        if value_kind(item.predicate) is ValueKind.SET:
            bucket = sets.setdefault(key, [])
            seen = {candidate.value.strip().lower() for candidate in bucket}
            if item.value.strip().lower() not in seen:
                bucket.append(item)
            continue
        current = scalars.get(key)
        if current is None or item.confidence > current.confidence:
            scalars[key] = item

    result: list[_RawCandidate] = []
    for key in order:
        if key in scalars:
            result.append(scalars[key])
        else:
            result.extend(sets.get(key, []))
    return result


def _user_message(request: ObservationRequest, known: Sequence[FactRecord]) -> str:
    lines: list[str] = []
    active = [fact for fact in known if fact.status is FactStatus.ACTIVE]
    if active:
        lines.append("已知事实（除非对方说法有变化，否则不要重复抽取）：")
        lines.extend(f"- {fact.predicate}: {fact.value}" for fact in active)
        lines.append("")
    if request.history:
        lines.append("背景历史（仅用于理解上下文，不是事实证据，不得从中抽取）：")

        lines.append(request.history)
        lines.append("")
    # scope（F1）：游戏类事实脱离“哪个游戏”就没意义，没给 scope 的候选会被直接丢弃。
    lines.append("")
    lines.append(
        "输出要求：游戏类谓词（game_identity / game_rank / game_skill / "
        "game_preference）**必须**带 scope，scope 就是那个游戏的名字"
        "（如 英雄联盟、永劫无间）；"
        "生活类（pet_attitude / food_preference / lifestyle_habit）可选 scope"
        "（如 宠物、口味）。没有 scope 的游戏类候选会被丢弃，"
        "因为“王者”不说哪个游戏会被安到别的游戏头上。"
        "同一个游戏的多个招式，拆成多条候选，不要拼成一句。"
    )

    lines.append("当前说话人的原文（唯一允许作为事实证据的来源）：")
    lines.append("<source_message>")
    lines.append(request.text)
    lines.append("</source_message>")
    return "\n".join(lines)


def _is_unquoted_source_quote(source_text: str, quote: str) -> bool:
    if not quote or quote not in source_text:
        return False
    trimmed = quote.strip()
    if len(trimmed) >= 2 and _QUOTE_PAIRS.get(trimmed[0]) == trimmed[-1]:
        return False
    start = 0
    while (index := source_text.find(quote, start)) >= 0:
        before = source_text[index - 1] if index > 0 else ""
        end = index + len(quote)
        after = source_text[end] if end < len(source_text) else ""
        quoted = any(
            before == opening and after == closing for opening, closing in _QUOTE_PAIRS.items()
        )
        if not quoted:
            return True
        start = index + 1
    return False


def _parse_candidates(raw: str) -> list[_RawCandidate]:
    """解析模型输出。**任何不符合预期的部分都丢弃，不猜。**"""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        LOGGER.debug("memory.parse_failed", sample=raw[:120])
        return []
    if not isinstance(payload, dict):
        return []
    items = payload.get("candidates")
    if not isinstance(items, list):
        return []

    parsed: list[_RawCandidate] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        predicate = parse_predicate(str(item.get("predicate", "")))
        if predicate is None:
            # 模型自己发明了谓词：丢弃。受控词表是硬边界。
            continue
        value = str(item.get("value", "")).strip()
        if not value or len(value) > 120:
            continue
        scope = normalize_scope(str(item.get("scope", "")))
        # 游戏类事实脱离对象就没意义："王者"不说哪个游戏会被安到别的游戏头上。
        # 模型没给 scope 就丢弃整条，不猜。
        if scope_required(predicate) and not scope:
            LOGGER.debug("memory.scope_missing", predicate=predicate.value)
            continue
        confidence = item.get("confidence", 0.8)
        if not isinstance(confidence, (int, float)):
            confidence = 0.8
        parsed.append(
            _RawCandidate(
                predicate=predicate,
                value=value,
                snippet=str(item.get("snippet", "")).strip()[:200],
                confidence=min(1.0, max(0.0, float(confidence))),
                scope=scope,
            )
        )
    return parsed


def _is_episode_correction(text: str) -> bool:
    if (
        "?" in text
        or "？" in text
        or any(marker in text for marker in ("是不是", "吗", "要不要", "如果", "假如", "可能"))
    ):
        return False
    return bool(_EPISODE_CORRECTION.search(text))


def _to_candidate(
    request: ObservationRequest,
    identity_id: str,
    item: _RawCandidate,
    *,
    text_snippet: str,
) -> MemoryCandidate:
    return MemoryCandidate(
        candidate_id=_candidate_id(
            identity_id,
            item.predicate,
            request.source_message_id,
            request.text,
            f"{item.scope}\u0000{item.value}",
        ),
        subject_identity_id=identity_id,
        predicate=item.predicate.value,
        scope=item.scope,
        value=item.value,
        # 只抽自述，所以来源固定 MESSAGE、信任等级固定 L2。
        source_kind=SourceKind.MESSAGE,
        trust_level=TrustLevel.L2_SELF_STATEMENT,
        occurred_at=request.occurred_at,
        source_message_id=request.source_message_id,
        source_ref=request.conversation_id,
        # 主语就是说话人本人，validator 靠这个判断 is_about_speaker。
        stated_by_identity_id=identity_id,
        # 片段要落库，落库前必须打码；它是"这条事实从哪来的"的唯一线索，不能整条丢。
        text_snippet=redact(text_snippet)[:200],
        sensitivity=Sensitivity.INTERNAL,
    )


def _candidate_id(
    identity_id: str,
    predicate: Predicate,
    source_message_id: str,
    text: str,
    value: str,
) -> str:
    """确定性 ID：同一条消息重复抽取不会产生两条候选。

    消息会因通道重投而被看到两次，抽取也可能重跑。用内容哈希做 ID，
    配合 ``ON CONFLICT DO NOTHING`` 天然去重。
    """
    digest = hashlib.sha256(
        f"{identity_id}\x00{predicate.value}\x00{source_message_id}\x00{text}\x00{value}".encode()
    ).hexdigest()
    return f"cand_{digest[:32]}"


def _fact_id(identity_id: str, predicate: str, at: datetime, value: str) -> str:
    """事实 ID 含时间与值：同一谓词每次变更都是新记录（版本链），
    但同一候选重跑两次会得到同一个 ID，避免重复版本。"""
    digest = hashlib.sha256(
        f"{identity_id}\x00{predicate}\x00{at.isoformat()}\x00{value}".encode()
    ).hexdigest()
    return f"fact_{digest[:32]}"
