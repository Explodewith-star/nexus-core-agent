"""记忆抽取与渲染的单元测试。

验证的是**边界**而不是模型能力：词表是硬边界、隐私黑名单是硬边界、
版本链语义（标量替换 / 集合并集）必须正确。这些错了会静默污染画像，
比抽取漏几条严重得多。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest

from nexus.modules.knowledge.application.conversation_memory import render_facts
from nexus.modules.knowledge.application.extract_memory import (
    MemoryExtractor,
    ObservationRequest,
)
from nexus.modules.knowledge.application.ports import (
    FactRepository,
    IdentityResolver,
    MemoryCandidateRepository,
    MemoryCandidateWrite,
    ObservationCommitStatus,
)
from nexus.modules.knowledge.domain.facts import FactLedger, FactRecord, FactStatus
from nexus.modules.knowledge.domain.memory import MemoryCandidate
from nexus.modules.knowledge.domain.taxonomy import (
    Predicate,
    ValueKind,
    contains_forbidden,
    merge_values,
    parse_predicate,
    redact,
    value_kind,
)
from nexus.modules.knowledge.domain.validation import ValidationReason, ValidationResult
from nexus.shared.application.llm import (
    LlmCallError,
    LlmMessage,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    LlmUsage,
)
from nexus.shared.domain.sensitivity import Sensitivity

NOW = datetime(2026, 10, 31, 10, 0, tzinfo=UTC)
#: 失效事实的关闭时间。必须严格晚于 valid_from，领域层拒绝零长度有效期。
CLOSED_AT = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
IDENTITY = "idn_test"
TENANT = "t1"


# ------------------------------------------------------------------ 测试替身


class FakeIdentity(IdentityResolver):
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls = 0
        self._error = error

    async def resolve(
        self,
        *,
        tenant_id: str,
        channel_type: str,
        channel_instance_id: str,
        channel_user_id: str,
        seen_at: datetime,
        display_name: str | None = None,
    ) -> str:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return IDENTITY


@dataclass
class FakeFacts:
    ledger: FactLedger = field(default_factory=FactLedger)
    saved: list[FactRecord] = field(default_factory=list)
    load_calls: int = 0
    invalidated_sources: set[tuple[str, str]] = field(default_factory=set)
    invalidation_calls: list[dict[str, object]] = field(default_factory=list)

    async def load_ledger(self, *, tenant_id: str, subject_identity_id: str) -> FactLedger:
        self.load_calls += 1
        return self.ledger

    async def save(
        self,
        *,
        tenant_id: str,
        workspace_id: str | None,
        records: Sequence[FactRecord],
    ) -> None:
        self.saved.extend(records)
        # 模拟真实仓储：把写入的行合并进账本，后续候选看到的是已更新的状态。
        by_id = {fact.fact_id: fact for fact in self.ledger.facts}
        for record in records:
            by_id[record.fact_id] = record
        self.ledger = FactLedger(facts=tuple(by_id.values()))

    async def source_invalidated(self, *, tenant_id: str, source_message_id: str) -> bool:
        return (tenant_id, source_message_id) in self.invalidated_sources

    async def is_correction_message(self, *, tenant_id: str, message_id: str) -> bool:
        return any(
            call["tenant_id"] == tenant_id
            and call["correction_message_id"] == message_id
            and call["reason_code"] == "corrected"
            for call in self.invalidation_calls
        )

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
        self.invalidation_calls.append(
            {
                "tenant_id": tenant_id,
                "subject_identity_id": subject_identity_id,
                "source_message_id": source_message_id,
                "correction_message_id": correction_message_id,
                "reason_code": reason_code,
                "at": at,
            }
        )
        self.invalidated_sources.add((tenant_id, source_message_id))
        return 1


@dataclass
class RecordedCandidate:
    candidate: MemoryCandidate
    validation: ValidationResult
    resulting_fact_id: str | None


@dataclass
class FakeCandidates:
    rows: list[RecordedCandidate] = field(default_factory=list)
    facts: FakeFacts | None = None

    async def commit_observation(
        self,
        *,
        tenant_id: str,
        workspace_id: str | None,
        subject_identity_id: str,
        source_message_id: str,
        expected_ledger: FactLedger,
        records: Sequence[FactRecord],
        candidates: Sequence[MemoryCandidateWrite],
        validated_at: datetime,
    ) -> ObservationCommitStatus:
        if self.facts is None:
            raise AssertionError("FakeCandidates must share the fake fact store")
        if (tenant_id, source_message_id) in self.facts.invalidated_sources:
            return ObservationCommitStatus.SOURCE_INVALIDATED
        if self.facts.ledger != expected_ledger:
            return ObservationCommitStatus.LEDGER_CHANGED
        await self.facts.save(tenant_id=tenant_id, workspace_id=workspace_id, records=records)
        self.rows.extend(
            RecordedCandidate(
                candidate=write.candidate,
                validation=write.validation,
                resulting_fact_id=write.resulting_fact_id,
            )
            for write in candidates
        )
        return ObservationCommitStatus.COMMITTED


class FakeLlm(LlmProvider):
    def __init__(self, payload: str | Exception) -> None:
        self._payload = payload
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        if isinstance(self._payload, Exception):
            raise self._payload
        return LlmResponse(text=self._payload, model=request.model, usage=LlmUsage(), latency_ms=1)


def observation(**overrides: object) -> ObservationRequest:
    base: dict[str, object] = {
        "tenant_id": TENANT,
        "channel_type": "wechat_desktop",
        "channel_instance_id": "wx-1",
        "channel_user_id": "wxid_friend",
        "conversation_id": "wxid_friend",
        "source_message_id": "wxid_friend:1",
        "text": "我最近在学摄影",
        "occurred_at": NOW,
    }
    base.update(overrides)
    return ObservationRequest(**base)  # type: ignore[arg-type]


def extractor(
    llm: LlmProvider, facts: FakeFacts, candidates: FakeCandidates, *, identity: Any = None
) -> MemoryExtractor:
    candidates.facts = facts
    return MemoryExtractor(
        llm=llm,
        identity=identity or FakeIdentity(),
        facts=facts,
        candidates=candidates,
    )


def llm_json(*items: dict[str, object]) -> str:
    import json

    return json.dumps({"candidates": list(items)}, ensure_ascii=False)


@pytest.mark.parametrize("body", ["", "[图片]", "[表情] [链接]", "[图片读取失败]"])
async def test_transport_placeholders_skip_identity_store_and_model(body: str) -> None:
    identity, facts, candidates = FakeIdentity(), FakeFacts(), FakeCandidates()
    llm = FakeLlm(llm_json())
    outcome = await extractor(llm, facts, candidates, identity=identity).observe(
        observation(text=body)
    )
    assert outcome.accepted == 0
    assert not llm.requests and identity.calls == 0 and facts.load_calls == 0
    assert not facts.saved and not candidates.rows


@pytest.mark.parametrize(
    "body",
    [
        "火锅说着玩",
        "我之前说晚上吃火锅是开玩笑的",
        "刚才说的周末露营计划取消了",
        "之前提到的安排不算，取消了",
        "那个计划是随口说的，不是真的",
    ],
)
async def test_episode_correction_messages_do_not_become_profile_facts(body: str) -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "favorite_food",
                "value": "火锅",
                "snippet": "火锅",
                "confidence": 0.99,
            }
        )
    )
    outcome = await extractor(llm, facts, candidates).observe(observation(text=body))
    assert outcome.candidates == outcome.accepted == outcome.rejected == 0
    assert not llm.requests and not facts.saved and not candidates.rows


async def test_registered_source_correction_can_extract_the_new_statement() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    await facts.invalidate_source(
        tenant_id="tenant-a",
        subject_identity_id="person-a",
        source_message_id="old-message",
        correction_message_id="correction-message",
        reason_code="corrected",
        at=NOW,
    )
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "city",
                "value": "上海",
                "snippet": "我现在住上海",
                "confidence": 0.99,
            }
        )
    )

    outcome = await extractor(llm, facts, candidates).observe(
        observation(
            source_message_id="correction-message",
            text="我之前说错了，我现在住上海",
        )
    )

    assert len(llm.requests) == 1
    assert outcome.candidates == 1


@pytest.mark.parametrize(
    "body",
    ["之前说的周末露营取消了吗？", "如果火锅计划取消，我就吃面", "要不要把周末安排取消？"],
)
async def test_questions_and_hypotheticals_are_not_authoritative_corrections(body: str) -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(llm_json())
    await extractor(llm, facts, candidates).observe(observation(text=body))
    assert len(llm.requests) == 1


async def test_invalidated_source_replay_never_reaches_model_or_fact_store() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    facts.invalidated_sources.add((TENANT, "wxid_friend:1"))
    llm = FakeLlm(llm_json())
    outcome = await extractor(llm, facts, candidates).observe(observation())
    assert outcome.error is None and outcome.source_blocked
    assert facts.load_calls == 0 and not llm.requests and not candidates.rows


async def test_correction_invalidation_forwards_exact_source_and_clock() -> None:
    facts = FakeFacts()
    service = extractor(FakeLlm(llm_json()), facts, FakeCandidates())
    changed = await service.invalidate_source(
        tenant_id=TENANT,
        subject_identity_id=IDENTITY,
        source_message_id="old-event-message",
        correction_message_id="new-correction-message",
        reason_code="corrected",
        at=CLOSED_AT,
    )
    assert changed == 1
    assert facts.invalidation_calls == [
        {
            "tenant_id": TENANT,
            "subject_identity_id": IDENTITY,
            "source_message_id": "old-event-message",
            "correction_message_id": "new-correction-message",
            "reason_code": "corrected",
            "at": CLOSED_AT,
        }
    ]


async def test_mixed_placeholder_and_real_statement_preserves_extraction() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "city",
                "value": "成都",
                "snippet": "我住成都",
                "confidence": 0.95,
            }
        )
    )
    outcome = await extractor(llm, facts, candidates).observe(observation(text="[图片] 我住成都"))
    assert outcome.accepted == 1
    assert "[图片]" not in llm.requests[0].messages[-1].content
    assert facts.saved[0].value == "成都"


async def test_scoped_name_is_not_promoted_to_global_fact() -> None:
    facts = FakeFacts()
    candidates = FakeCandidates(facts=facts)
    service = MemoryExtractor(
        llm=FakeLlm(
            llm_json(
                {
                    "predicate": "nickname",
                    "value": "阿林",
                    "snippet": "叫我阿林",
                    "confidence": 0.95,
                }
            )
        ),
        identity=FakeIdentity(),
        facts=facts,
        candidates=candidates,
        scoped_names=True,
    )
    outcome = await service.observe(observation(text="叫我阿林"))
    assert outcome.rejected == 1 and outcome.accepted == 0
    assert facts.saved == [] and candidates.rows == []


def active(facts: FakeFacts, predicate: str) -> FactRecord | None:
    return facts.ledger.active(IDENTITY, predicate)


# ---------------------------------------------------------------- 受控词表


def test_unknown_predicate_is_dropped() -> None:
    """模型发明谓词必须被丢弃——受控词表是硬边界。"""
    assert parse_predicate("tech_stack") is None
    assert parse_predicate("技术") is None
    assert parse_predicate("INTEREST") is Predicate.INTEREST


def test_set_and_scalar_predicates_are_classified() -> None:
    assert value_kind(Predicate.INTEREST) is ValueKind.SET
    assert value_kind(Predicate.PET) is ValueKind.SET
    assert value_kind(Predicate.CITY) is ValueKind.SCALAR
    assert value_kind(Predicate.MBTI) is ValueKind.SCALAR


def test_merge_values_dedupes_and_keeps_order() -> None:
    assert merge_values("骑行、养猫", "摄影") == "骑行、养猫、摄影"
    assert merge_values("骑行", "骑行") == "骑行"
    assert merge_values(None, "摄影") == "摄影"
    # 逗号与顿号混用时也要归一
    assert merge_values("骑行, 养猫", "摄影") == "骑行、养猫、摄影"


# ------------------------------------------------------------ 隐私黑名单


@pytest.mark.parametrize(
    "text",
    [
        "我电话 13812345678",
        "身份证 110101199001011234",
        "卡号 6222021234567890",
        "邮箱 a.b@example.com",
        "密码 sk-abcdefgh12345678",
        "服务器 192.168.1.1",
        "生日 1990-01-01",
        "地址 四川省成都市武侯区人民路 5 号 3 栋",
    ],
)
def test_forbidden_patterns_are_caught(text: str) -> None:
    assert contains_forbidden(text) is True


def test_normal_chat_is_not_flagged() -> None:
    assert contains_forbidden("我最近在学摄影") is False
    assert contains_forbidden("我是 INFP") is False


# ------------------------------------------------------------ 抽取主流程


async def test_self_statement_becomes_active_fact() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(llm_json({"predicate": "interest", "value": "摄影", "snippet": "我最近在学摄影"}))

    outcome = await extractor(llm, facts, candidates).observe(observation())

    assert outcome.accepted == 1
    assert outcome.rejected == 0
    fact = active(facts, "interest")
    assert fact is not None
    assert fact.value == "摄影"
    assert fact.status is FactStatus.ACTIVE


async def test_private_content_never_reaches_candidate_table() -> None:
    """隐私内容连候选表都不该进——不留"曾经尝试记录"的痕迹。"""
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json({"predicate": "nickname", "value": "13812345678", "snippet": "我电话 13812345678"})
    )

    outcome = await extractor(llm, facts, candidates).observe(
        observation(text="我电话 13812345678，叫我阿三")
    )

    assert outcome.rejected == 1
    assert candidates.rows == []
    assert active(facts, "nickname") is None


async def test_sensitive_text_only_redacts_snippet_not_the_fact() -> None:
    """一句话里顺带提了手机号，不该连带丢掉这句话里的正常信息。

    但落库的片段必须打码——片段是"这条事实从哪来"的线索，不能不要，
    也不能原样存。
    """
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "interest",
                "value": "摄影",
                "snippet": "我电话 13812345678，最近在学摄影",
            }
        )
    )

    outcome = await extractor(llm, facts, candidates).observe(
        observation(text="我电话 13812345678，最近在学摄影")
    )

    assert outcome.accepted == 1
    assert outcome.rejected == 0
    assert active(facts, "interest") is not None
    stored = candidates.rows[0].candidate.text_snippet
    assert "13812345678" not in stored
    assert "摄影" in stored
    assert candidates.rows[0].candidate.source_message_id == "wxid_friend:1"


def test_redact_replaces_sensitive_spans_and_keeps_the_rest() -> None:
    text = "我电话 13812345678，住四川省成都市武侯区人民路 5 号 3 栋，喜欢摄影"
    redacted = redact(text)

    assert "13812345678" not in redacted
    assert "人民路 5 号" not in redacted
    assert "喜欢摄影" in redacted
    assert contains_forbidden(redacted) is False


async def test_unknown_predicate_from_model_is_ignored() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(llm_json({"predicate": "tech_stack", "value": "PostgreSQL"}))

    outcome = await extractor(llm, facts, candidates).observe(observation())

    assert outcome.candidates == 0
    assert candidates.rows == []


async def test_set_predicate_merges_instead_of_replacing() -> None:
    """集合型谓词不能把已有爱好冲掉——这是分 scalar/set 的全部意义。"""
    facts, candidates = FakeFacts(), FakeCandidates()
    existing = FactRecord(
        fact_id="fact_existing",
        subject_identity_id=IDENTITY,
        predicate="interest",
        value="骑行、养猫",
        status=FactStatus.ACTIVE,
        valid_from=NOW,
        source_candidate_id="cand_old",
        source_message_id="old-message",
    )
    facts.ledger = FactLedger(facts=(existing,))
    llm = FakeLlm(llm_json({"predicate": "interest", "value": "摄影", "snippet": "我最近在学摄影"}))

    await extractor(llm, facts, candidates).observe(observation())

    merged = active(facts, "interest")
    assert merged is not None
    assert merged.value == "骑行、养猫、摄影"
    # 旧版本必须保留并标 SUPERSEDED，不能物理覆盖
    superseded = [f for f in facts.ledger.facts if f.fact_id == "fact_existing"]
    assert superseded and superseded[0].status is FactStatus.SUPERSEDED
    assert superseded[0].superseded_by_id == merged.fact_id


async def test_scalar_predicate_supersedes_on_change() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    existing = FactRecord(
        fact_id="fact_city",
        subject_identity_id=IDENTITY,
        predicate="city",
        value="成都",
        status=FactStatus.ACTIVE,
        valid_from=NOW,
        source_candidate_id="cand_old",
        source_message_id="old-message",
    )
    facts.ledger = FactLedger(facts=(existing,))
    llm = FakeLlm(llm_json({"predicate": "city", "value": "杭州", "snippet": "我搬到杭州了"}))

    await extractor(llm, facts, candidates).observe(observation(text="我搬到杭州了"))

    current = active(facts, "city")
    assert current is not None
    assert current.value == "杭州"
    old = next(f for f in facts.ledger.facts if f.fact_id == "fact_city")
    assert old.status is FactStatus.SUPERSEDED


async def test_unchanged_value_produces_no_new_version() -> None:
    """值没变就不能产生新版本，否则重复抽取会堆出一串内容相同的记录。"""
    facts, candidates = FakeFacts(), FakeCandidates()
    existing = FactRecord(
        fact_id="fact_city",
        subject_identity_id=IDENTITY,
        predicate="city",
        value="成都",
        status=FactStatus.ACTIVE,
        valid_from=NOW,
        source_candidate_id="cand_old",
        source_message_id="old-message",
    )
    facts.ledger = FactLedger(facts=(existing,))
    llm = FakeLlm(llm_json({"predicate": "city", "value": "成都", "snippet": "我在成都"}))

    outcome = await extractor(llm, facts, candidates).observe(observation(text="我在成都"))

    assert outcome.facts_written == 0
    assert facts.saved == []


async def test_same_timestamp_supersede_does_not_collapse() -> None:
    """同一秒内改口也不能丢更新。

    微信 create_time 只到秒，旧事实与本次观察的 valid_from 可能完全相同；
    这时按"有效期必须严格为正"的领域规则会直接抛错，更新就丢了。
    """
    facts, candidates = FakeFacts(), FakeCandidates()
    facts.ledger = FactLedger(
        facts=(
            FactRecord(
                fact_id="fact_city",
                subject_identity_id=IDENTITY,
                predicate="city",
                value="成都",
                status=FactStatus.ACTIVE,
                valid_from=NOW,
                source_candidate_id="cand_old",
                source_message_id="old-message",
            ),
        )
    )
    llm = FakeLlm(llm_json({"predicate": "city", "value": "杭州", "snippet": "我搬到杭州了"}))

    # occurred_at 与旧事实的 valid_from 完全相同
    await extractor(llm, facts, candidates).observe(
        observation(text="我搬到杭州了", occurred_at=NOW)
    )

    current = active(facts, "city")
    assert current is not None
    assert current.value == "杭州"
    old = next(f for f in facts.ledger.facts if f.fact_id == "fact_city")
    assert old.status is FactStatus.SUPERSEDED
    assert old.valid_to is not None
    assert old.valid_to > old.valid_from


async def test_conflicting_scalar_candidates_in_one_message_keep_highest_confidence() -> None:
    """一条消息里同一个标量谓词出现两个值时，取置信度高的那个。

    全留着既无法确定哪个是真的，也会让第二次 supersede 撞上同一时间戳。
    """
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "city",
                "value": "成都",
                "confidence": 0.4,
                "snippet": "我在成都",
            },
            {
                "predicate": "city",
                "value": "重庆",
                "confidence": 0.9,
                "snippet": "我在成都，不过也可能在重庆",
            },
        )
    )

    await extractor(llm, facts, candidates).observe(observation(text="我在成都，不过也可能在重庆"))

    current = active(facts, "city")
    assert current is not None
    assert current.value == "重庆"
    assert len([f for f in facts.ledger.facts if f.predicate == "city"]) == 1


async def test_multiple_values_for_set_predicate_are_all_merged() -> None:
    """集合谓词的多个值不能像标量那样只留一个，要全部并进同一行。"""
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "interest",
                "value": "摄影",
                "confidence": 0.9,
                "snippet": "我最近在学摄影",
            },
            {
                "predicate": "interest",
                "value": "骑行",
                "confidence": 0.5,
                "snippet": "我爱骑行",
            },
        )
    )

    await extractor(llm, facts, candidates).observe(observation(text="我最近在学摄影，也爱骑行"))

    current = active(facts, "interest")
    assert current is not None
    assert set(current.value.split("、")) == {"摄影", "骑行"}
    assert len([f for f in facts.ledger.facts if f.predicate == "interest"]) == 1


async def test_third_person_statement_is_not_extracted_as_own_fact() -> None:
    """抽取器把主语锁死成说话人；模型若仍返回内容，也是记在说话人自己名下。

    这条测试固定的是"不会把别人的事写成自己的"这一契约的另一半：
    候选的 stated_by 必须等于 subject，validator 才认它是自述。
    """
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "pet",
                "value": "老王养的狗",
                "snippet": "老王养的狗挺可爱",
            }
        )
    )

    await extractor(llm, facts, candidates).observe(observation(text="老王养的狗挺可爱"))

    stored = candidates.rows[0].candidate
    assert stored.stated_by_identity_id == stored.subject_identity_id == IDENTITY
    # 2026-11-12 起：指向别人**不再直接丢弃**，而是降级成待审的第三方信息。
    # 丢弃的后果是「介绍过的人」永远进不了记忆（实测 fact_records 搜"洋" 0 条）。
    assert candidates.rows[0].validation.status.value == "needs_review"
    assert active(facts, "pet") is None


async def test_history_quote_cannot_become_a_speaker_fact() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "favorite_food",
                "value": "只吃红汤",
                "snippet": "鸳鸯锅我只吃红的那半边",
            }
        )
    )

    outcome = await extractor(llm, facts, candidates).observe(
        observation(
            source_message_id="wxid_friend:2",
            text="那你现在应该有这个功能了",
            history="鲸鱼宝宝：鸳鸯锅我只吃红的那半边",
        )
    )

    assert outcome.rejected == 1
    assert candidates.rows[0].validation.reasons == (ValidationReason.SOURCE_EVIDENCE_MISMATCH,)
    assert candidates.rows[0].candidate.source_message_id == "wxid_friend:2"
    assert candidates.rows[0].candidate.text_snippet == ""
    assert active(facts, "favorite_food") is None


async def test_quoted_words_in_current_message_are_not_self_evidence() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "favorite_food",
                "value": "喜欢火锅",
                "snippet": "我喜欢火锅",
            }
        )
    )
    text = "我转述了朋友的话：“我喜欢火锅”"

    outcome = await extractor(llm, facts, candidates).observe(observation(text=text))

    assert outcome.rejected == 1
    assert candidates.rows[0].validation.reasons == (ValidationReason.SOURCE_EVIDENCE_MISMATCH,)
    assert active(facts, "favorite_food") is None


async def test_implicit_preference_without_explicit_marker_is_not_persisted() -> None:
    """没有「喜欢/爱吃」这类明确措辞，即使有主语也不落库。

    **注意与上一版的区别**：省略主语不再直接判死（中文口语普遍省略，
    2026-11-12 实测 54% 候选因此被误杀），挡在门外的是"没明确说自己偏好"。
    """
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "favorite_food",
                "value": "偏爱鸳鸯锅",
                "snippet": "鸳鸯锅比较有力气",
            }
        )
    )

    outcome = await extractor(llm, facts, candidates).observe(observation(text="鸳鸯锅比较有力气"))

    assert outcome.rejected == 1
    assert candidates.rows[0].validation.reasons == (ValidationReason.EXPLICIT_PREFERENCE_MISSING,)
    assert active(facts, "favorite_food") is None


async def test_omitted_subject_is_treated_as_self_statement() -> None:
    """中文省略主语很常见（「起码周末双休」「早11到晚9」），按自述处理。

    旧规则要求句子里出现「我」，于是 67 条候选里 36 条被 self_reference_missing 拒掉。
    抽取器本来就把主语限制成说话人，这里再要求一次只是丢掉真实信息。
    """
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "daily_routine",
                "value": "早11到晚9",
                "snippet": "早11到晚9",
            }
        )
    )

    await extractor(llm, facts, candidates).observe(observation(text="早11到晚9"))

    assert candidates.rows[0].validation.accepted is True
    assert active(facts, "daily_routine") is not None


async def test_opinion_about_food_is_not_stored_as_a_food_preference() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "favorite_food",
                "value": "偏爱鸳鸯锅",
                "snippet": "我觉得鸳鸯锅比较有力气",
            }
        )
    )

    outcome = await extractor(llm, facts, candidates).observe(
        observation(text="我觉得鸳鸯锅比较有力气")
    )

    assert outcome.rejected == 1
    assert candidates.rows[0].validation.reasons == (ValidationReason.EXPLICIT_PREFERENCE_MISSING,)
    assert active(facts, "favorite_food") is None


async def test_hearsay_about_speaker_is_not_self_evidence() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "favorite_food",
                "value": "喜欢火锅",
                "snippet": "我朋友说我喜欢火锅",
            }
        )
    )
    text = "我朋友说我喜欢火锅"

    outcome = await extractor(llm, facts, candidates).observe(observation(text=text))

    # 转述别人的话 → 降级待审，不再直接丢弃（否则第三方信息永远进不了库）。
    assert outcome.needs_review == 1
    assert candidates.rows[0].validation.status.value == "needs_review"
    assert active(facts, "favorite_food") is None


async def test_low_confidence_still_stored_but_confidence_recorded() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "interest",
                "value": "摄影",
                "confidence": 0.2,
                "snippet": "我最近在学摄影",
            }
        )
    )

    await extractor(llm, facts, candidates).observe(observation())

    fact = active(facts, "interest")
    assert fact is not None
    assert fact.confidence == pytest.approx(0.2)


async def test_llm_failure_does_not_raise() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(LlmCallError("boom", retryable=True))

    outcome = await extractor(llm, facts, candidates).observe(observation())

    assert outcome.error == "llm_failed"
    assert facts.saved == []


async def test_identity_failure_does_not_raise() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(llm_json({"predicate": "interest", "value": "摄影"}))

    outcome = await extractor(
        llm, facts, candidates, identity=FakeIdentity(error=RuntimeError("db down"))
    ).observe(observation())

    assert outcome.error == "identity_failed"


async def test_empty_candidates_skip_storage() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    llm = FakeLlm(llm_json())

    outcome = await extractor(llm, facts, candidates).observe(observation())

    assert outcome.candidates == 0
    assert candidates.rows == []


async def test_prompt_carries_source_verified_facts_to_avoid_duplicates() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    facts.ledger = FactLedger(
        facts=(
            FactRecord(
                fact_id="f1",
                subject_identity_id=IDENTITY,
                predicate="interest",
                value="骑行",
                status=FactStatus.ACTIVE,
                valid_from=NOW,
                source_candidate_id="c1",
                source_message_id="old-message",
            ),
        )
    )
    llm = FakeLlm(llm_json())

    await extractor(llm, facts, candidates).observe(observation())

    user = next(m for m in llm.requests[0].messages if m.role.value == "user")
    assert "interest: 骑行" in user.content


async def test_prompt_omits_legacy_facts_without_message_provenance() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    facts.ledger = FactLedger(
        facts=(
            FactRecord(
                fact_id="legacy",
                subject_identity_id=IDENTITY,
                predicate="interest",
                value="摄影",
                status=FactStatus.ACTIVE,
                valid_from=NOW,
                source_candidate_id="legacy_candidate",
            ),
        )
    )
    llm = FakeLlm(llm_json())

    await extractor(llm, facts, candidates).observe(observation())

    user = next(message for message in llm.requests[0].messages if message.role.value == "user")
    assert "interest: 摄影" not in user.content


async def test_new_verified_fact_replaces_legacy_unverified_set_value() -> None:
    facts, candidates = FakeFacts(), FakeCandidates()
    legacy = FactRecord(
        fact_id="legacy_food",
        subject_identity_id=IDENTITY,
        predicate="favorite_food",
        value="偏爱鸳鸯锅",
        status=FactStatus.ACTIVE,
        valid_from=NOW,
        source_candidate_id="legacy_candidate",
    )
    facts.ledger = FactLedger(facts=(legacy,))
    llm = FakeLlm(
        llm_json(
            {
                "predicate": "favorite_food",
                "value": "喜欢火锅",
                "snippet": "我喜欢火锅",
            }
        )
    )

    await extractor(llm, facts, candidates).observe(observation(text="我喜欢火锅"))

    current = active(facts, "favorite_food")
    assert current is not None
    assert current.value == "喜欢火锅"
    assert current.source_message_id == "wxid_friend:1"
    replaced = next(item for item in facts.ledger.facts if item.fact_id == "legacy_food")
    assert replaced.status is FactStatus.SUPERSEDED


# ------------------------------------------------------------------ 渲染


def fact(predicate: str, value: str, status: FactStatus = FactStatus.ACTIVE) -> FactRecord:
    return FactRecord(
        fact_id=f"f-{predicate}-{value}",
        subject_identity_id=IDENTITY,
        predicate=predicate,
        value=value,
        status=status,
        valid_from=NOW,
        valid_to=CLOSED_AT if status is not FactStatus.ACTIVE else None,
        superseded_by_id="f-next" if status is FactStatus.SUPERSEDED else None,
        source_candidate_id="c1",
        source_message_id="message:c1",
        sensitivity=Sensitivity.INTERNAL,
    )


def test_render_is_empty_without_facts() -> None:
    assert render_facts(()) == ""


def test_render_orders_by_profile_logic_not_alphabet() -> None:
    rendered = render_facts(
        (fact("interest", "摄影"), fact("nickname", "老张"), fact("city", "成都"))
    )
    lines = rendered.splitlines()
    assert "称呼" in lines[1]
    assert "所在城市" in lines[2]
    assert "爱好" in lines[3]


def test_render_excludes_superseded_facts() -> None:
    """旧偏好不能出现在 Prompt 里，否则模型会以为它仍然成立。"""
    rendered = render_facts(
        (
            fact("city", "成都", status=FactStatus.SUPERSEDED),
            fact("city", "杭州"),
        )
    )
    assert "成都" not in rendered
    assert "杭州" in rendered


def test_render_uses_human_labels() -> None:
    rendered = render_facts((fact("mbti", "INFP"),))
    assert "MBTI：INFP" in rendered


# ------------------------------------------------------------------ 端口契约


def test_fact_repository_protocol_is_satisfied_by_fake() -> None:
    """FakeFacts 必须与 Port 结构一致，否则真实实现换了签名测试也不会红。"""
    repository: FactRepository = FakeFacts()
    assert repository is not None


def test_candidate_repository_protocol_is_satisfied_by_fake() -> None:
    repository: MemoryCandidateRepository = FakeCandidates()
    assert repository is not None


def _unused(_: LlmMessage) -> None:  # pragma: no cover - 保持导入被引用
    return None
