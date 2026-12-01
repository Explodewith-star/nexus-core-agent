"""遗忘执行器的单元测试。

要锁住的是**语义**，不是"函数被调到了"：

* 三个未实现的子系统必须报 ``not_applicable`` 而不是"成功"——算成成功会让
  审计说谎，将来真接入图谱投影时会以为历史请求已经清过了；
* 向量清理失败必须让 ``vector_index`` 落到 failed，从而让状态变成
  ``partial``。把失败吞掉就等于"用户以为删了、其实还能召回"；
* 审计里**不放被删的内容**：审计是"记住了什么被删"，不是删掉的备份。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from unittest.mock import patch

from nexus.modules.knowledge.application.forget import (
    ForgetExecutor,
    VectorPurger,
    _fragments_of,
)
from nexus.modules.knowledge.application.ports import ForgetRun, ForgotFacts, PendingForget
from nexus.modules.knowledge.domain.forget import DEFAULT_TARGETS, ForgetRequest, ForgetTarget
from nexus.shared.application.audit import AuditEntry

NOW = datetime(2026, 10, 31, 22, 0, tzinfo=UTC)
TENANT = "t1"
IDENTITY = "idn_test"


class FixedClock:
    def now(self) -> datetime:
        return NOW


@dataclass
class FakeStore:
    facts: ForgotFacts = field(
        default_factory=lambda: ForgotFacts(fact_ids=("f1", "f2"), values=("成都", "摄影、爬山"))
    )
    deleted_candidates: int = 3
    deleted_commitments: int = 2
    fact_calls: list[tuple[str, ...]] = field(default_factory=list)
    candidate_calls: list[tuple[str, ...]] = field(default_factory=list)
    commitment_calls: list[tuple[str, ...]] = field(default_factory=list)
    error: Exception | None = None

    async def delete_facts(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
        request_id: int | None = None,
    ) -> ForgotFacts:
        self.fact_calls.append(tuple(predicates))
        if self.error is not None:
            raise self.error
        return self.facts

    async def delete_candidates(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
        candidate_ids: Sequence[str] | None = None,
    ) -> int:
        self.candidate_calls.append(tuple(predicates))
        if self.error is not None:
            raise self.error
        return self.deleted_candidates

    async def delete_commitments(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
        commitment_ids: Sequence[str] | None = None,
    ) -> int:
        self.commitment_calls.append(tuple(predicates))
        if predicates and "commitment" not in predicates:
            return 0
        if self.error is not None:
            raise self.error
        return self.deleted_commitments


@dataclass
class FakeVectors:
    objects: int = 2
    containing: int = 1
    sources: int = 0
    object_calls: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    containing_calls: list[tuple[str, ...]] = field(default_factory=list)
    source_calls: list[tuple[str, ...]] = field(default_factory=list)
    error: Exception | None = None

    async def purge_objects(
        self, *, tenant_id: str, object_type: str, object_ids: Sequence[str]
    ) -> int:
        self.object_calls.append((object_type, tuple(object_ids)))
        if self.error is not None:
            raise self.error
        return self.objects

    async def purge_sources(self, *, tenant_id: str, source_message_ids: Sequence[str]) -> int:
        self.source_calls.append(tuple(source_message_ids))
        if self.error is not None:
            raise self.error
        return self.sources

    async def purge_containing_text(
        self, *, tenant_id: str, subject_identity_id: str, fragments: Sequence[str]
    ) -> int:
        self.containing_calls.append(tuple(fragments))
        if self.error is not None:
            raise self.error
        return self.containing


@dataclass
class FakeRequestLog:
    opened: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = field(default_factory=list)
    marks: list[tuple[str, ...]] = field(default_factory=list)
    closed: list[tuple[str, datetime]] = field(default_factory=list)
    stored: dict[int, ForgetRequest] = field(default_factory=dict)
    tenants: dict[int, str] = field(default_factory=dict)
    current_status: dict[int, str] = field(default_factory=dict)
    current_marks: dict[int, tuple[str, ...]] = field(default_factory=dict)
    statuses: list[str] = field(default_factory=list)
    _next_id: int = 1

    async def open(
        self,
        *,
        tenant_id: str,
        request: ForgetRequest,
        requested_by: str,
        status: str = "pending",
        requested_at: datetime | None = None,
    ) -> int:
        self.opened.append(
            (tenant_id, tuple(request.predicates), tuple(sorted(i.value for i in request.targets)))
        )
        request_id = self._next_id
        self._next_id += 1
        self.statuses.append(status)
        self.stored[request_id] = request
        self.tenants[request_id] = tenant_id
        self.current_status[request_id] = status
        return request_id

    async def begin(self, *, request_id: int, tenant_id: str) -> ForgetRun | None:
        status = self.current_status.get(request_id)
        if self.tenants.get(request_id) != tenant_id or status not in {"pending", "partial"}:
            return None
        self.current_status[request_id] = "executing"
        return ForgetRun(
            request=self.stored[request_id],
            previous_status=status,
            completed_targets=self.current_marks.get(request_id, ()),
        )

    async def find_pending(
        self, *, tenant_id: str, subject_identity_id: str
    ) -> PendingForget | None:
        return None

    async def transition_confirmation(
        self, *, request_id: int, tenant_id: str, status: str, at: datetime
    ) -> bool:
        if (
            self.tenants.get(request_id) != tenant_id
            or self.current_status.get(request_id) != "awaiting_confirmation"
        ):
            return False
        self.current_status[request_id] = status
        return True

    async def mark_targets(
        self, *, request_id: int, tenant_id: str, completed: Sequence[str]
    ) -> None:
        self.marks.append(tuple(sorted(completed)))
        self.current_marks[request_id] = tuple(sorted(completed))

    async def close(self, *, request_id: int, tenant_id: str, status: str, at: datetime) -> None:
        self.closed.append((status, at))
        self.current_status[request_id] = status


@dataclass
class FakeAudit:
    entries: list[AuditEntry] = field(default_factory=list)

    async def append(self, entry: AuditEntry) -> None:
        self.entries.append(entry)


@dataclass
class FakeEpisodes:
    related_count: int = 0
    related_calls: list[tuple[tuple[str, ...], tuple[str, ...]]] = field(default_factory=list)

    async def forget(
        self, *, tenant_id: str, subject_identity_id: str, predicates: Sequence[str]
    ) -> int:
        return 4 if not predicates or "episode" in predicates else 0

    async def forget_with_counts(
        self,
        *,
        tenant_id: str,
        subject_identity_id: str,
        predicates: Sequence[str],
        source_message_ids: Sequence[str],
        fragments: Sequence[str],
    ) -> tuple[int, int]:
        self.related_calls.append((tuple(source_message_ids), tuple(fragments)))
        return (4 if not predicates or "episode" in predicates else self.related_count, 0)


async def test_implemented_social_target_is_counted_and_audited() -> None:
    _, store, vectors, requests, audit = executor()
    service = ForgetExecutor(
        store=store,
        vectors=vectors,
        requests=requests,
        audit=audit,
        clock=FixedClock(),
        social=FakeEpisodes(),
        episodes=FakeEpisodes(),
    )
    outcome = await service.execute(request(), tenant_id=TENANT)
    assert outcome.deleted_social == 4
    assert "social" in outcome.completed_targets
    assert "social" not in outcome.not_applicable_targets
    assert audit.entries[0].detail["deleted_social"] == 4


def executor(
    *,
    store: FakeStore | None = None,
    vectors: FakeVectors | None = None,
    requests: FakeRequestLog | None = None,
    audit: FakeAudit | None = None,
) -> tuple[ForgetExecutor, FakeStore, FakeVectors, FakeRequestLog, FakeAudit]:
    store = store or FakeStore()
    vectors = vectors or FakeVectors()
    requests = requests or FakeRequestLog()
    audit = audit or FakeAudit()
    return (
        ForgetExecutor(
            store=store,
            vectors=vectors,
            requests=requests,
            audit=audit,
            clock=FixedClock(),
            episodes=FakeEpisodes(),
        ),
        store,
        vectors,
        requests,
        audit,
    )


def request(**overrides: object) -> ForgetRequest:
    base: dict[str, object] = {"subject_identity_id": IDENTITY}
    base.update(overrides)
    return ForgetRequest(**base)  # type: ignore[arg-type]


# ------------------------------------------------------------ 目标映射


async def test_all_default_targets_are_accounted_for() -> None:
    """每个必需目标都必须有结论：要么完成、要么不适用、要么失败。"""
    ex, _, _, _, _ = executor()

    outcome = await ex.execute(request(), tenant_id=TENANT)

    covered = set(outcome.completed_targets) | set(outcome.not_applicable_targets)
    assert covered == {item.value for item in DEFAULT_TARGETS}
    assert outcome.status == "completed"


async def test_unimplemented_subsystems_are_not_counted_as_done() -> None:
    """图谱投影 / 摘要 / 缓存不存在，就必须如实说「不适用」。

    算成成功会让审计说谎：将来真接入图谱投影时，会以为历史请求已经清过了。
    """
    ex, _, _, _, _ = executor()

    outcome = await ex.execute(request(), tenant_id=TENANT)

    assert set(outcome.not_applicable_targets) == {
        ForgetTarget.GRAPH_PROJECTION.value,
        ForgetTarget.SUMMARY.value,
        ForgetTarget.CACHE.value,
        ForgetTarget.SOCIAL.value,
    }
    assert ForgetTarget.GRAPH_PROJECTION.value not in outcome.completed_targets


async def test_fact_and_candidate_deletion_are_both_executed() -> None:
    ex, store, _, _, _ = executor()

    outcome = await ex.execute(request(predicates=("city",)), tenant_id=TENANT)

    assert store.fact_calls == [("city",)]
    assert store.candidate_calls == [("city",)]
    assert store.commitment_calls == [("city",)]
    assert outcome.deleted_facts == 2
    assert outcome.deleted_candidates == 3
    assert outcome.deleted_commitments == 0


async def test_empty_predicates_means_everything() -> None:
    """空谓词列表是最危险的一档：忘掉这个人的全部。语义必须显式成立。"""
    ex, store, _, requests, _ = executor()

    await ex.execute(request(), tenant_id=TENANT)

    assert store.fact_calls == [()]
    assert store.candidate_calls == [()]
    assert store.commitment_calls == [()]
    assert requests.opened[0][1] == ()


async def test_commitment_predicate_forgets_confirmed_conversation_notes() -> None:
    ex, store, _, _, _ = executor()

    outcome = await ex.execute(request(predicates=("commitment",)), tenant_id=TENANT)

    assert store.commitment_calls == [("commitment",)]
    assert outcome.deleted_commitments == 2


# ------------------------------------------------------------ 向量清理


async def test_vectors_are_purged_by_value_not_only_by_id() -> None:
    """只删事实自身的向量不够——"我住在成都"那句话的向量还在，
    语义召回照样能把它捞回来。所以必须按被遗忘的值再清一遍消息向量。
    """
    ex, _, vectors, _, _ = executor()

    outcome = await ex.execute(request(), tenant_id=TENANT)

    assert vectors.object_calls == [("fact", ("f1", "f2"))]
    # 集合值要拆开：整串 "摄影、爬山" 拿去匹配永远不命中
    assert set(vectors.containing_calls[0]) == {"成都", "摄影", "爬山"}
    assert outcome.deleted_vectors == 3


async def test_vector_purge_failure_makes_status_partial() -> None:
    """清理失败绝不能记成成功——那会让"已遗忘"变成谎话。"""
    ex, _store, _vectors, _requests, audit = executor(
        vectors=FakeVectors(error=RuntimeError("db down"))
    )

    outcome = await ex.execute(request(), tenant_id=TENANT)

    assert outcome.status == "partial"
    assert ForgetTarget.VECTOR_INDEX.value in outcome.failed_targets
    assert outcome.succeeded is False
    assert audit.entries[0].outcome == "partial"


async def test_failed_forgetting_does_not_log_deleted_content() -> None:
    secret = "private-forgotten-content"
    ex, _, _, _, _ = executor(vectors=FakeVectors(error=RuntimeError(secret)))

    with patch("nexus.modules.knowledge.application.forget.LOGGER.warning") as warning:
        outcome = await ex.execute(request(), tenant_id=TENANT)

    assert outcome.status == "partial"
    assert secret not in repr(warning.call_args_list)
    assert warning.call_args.kwargs["error_type"] == "RuntimeError"


async def test_forgotten_sources_are_used_for_episodes_and_vectors_after_restart() -> None:
    store = FakeStore(facts=ForgotFacts(source_message_ids=("message-a",)))
    vectors = FakeVectors(sources=2)
    episodes = FakeEpisodes(related_count=1)
    audit = FakeAudit()
    ex = ForgetExecutor(
        store=store,
        vectors=vectors,
        requests=FakeRequestLog(),
        audit=audit,
        clock=FixedClock(),
        episodes=episodes,
    )

    outcome = await ex.execute(request(predicates=("city",)), tenant_id=TENANT)

    assert outcome.succeeded
    assert episodes.related_calls == [(("message-a",), ())]
    assert vectors.source_calls == [("message-a",)]
    assert outcome.deleted_episodes == 1
    assert outcome.deleted_vectors == 2
    assert "message-a" not in repr(audit.entries[0].detail)


async def test_partial_resume_never_claims_unrecoverable_vector_cleanup_completed() -> None:
    store = FakeStore()
    vectors = FakeVectors(error=RuntimeError("index unavailable"))
    ex, _, _, _, _ = executor(store=store, vectors=vectors)
    first = await ex.execute(request(predicates=("city",)), tenant_id=TENANT)
    assert first.status == "partial"
    assert ForgetTarget.VECTOR_INDEX.value in first.failed_targets

    store.facts = ForgotFacts(source_message_ids=("message-a",))
    vectors.error = None
    resumed = await ex.resume(request_id=first.request_id, tenant_id=TENANT)

    assert resumed is not None
    assert vectors.source_calls == [("message-a",)]
    assert resumed.status == "partial"
    assert ForgetTarget.VECTOR_INDEX.value in resumed.failed_targets
    assert ForgetTarget.VECTOR_INDEX.value not in resumed.completed_targets


async def test_unmatchable_value_cannot_be_reported_as_fully_forgotten() -> None:
    store = FakeStore(facts=ForgotFacts(fact_ids=("f1",), values=("猫",)))
    ex, _, vectors, _, _ = executor(store=store)

    outcome = await ex.execute(request(predicates=("interest",)), tenant_id=TENANT)

    assert vectors.object_calls == [("fact", ("f1",))]
    assert outcome.status == "partial"
    assert ForgetTarget.EPISODE.value in outcome.failed_targets
    assert ForgetTarget.VECTOR_INDEX.value in outcome.failed_targets


async def test_resume_requires_matching_tenant_and_unclaimed_request() -> None:
    ex, store, _, requests, _ = executor()
    request_id = await requests.open(
        tenant_id=TENANT, request=request(), requested_by="", status="pending"
    )

    assert await ex.resume(request_id=request_id, tenant_id="other-tenant") is None
    assert store.fact_calls == []
    assert await requests.begin(request_id=request_id, tenant_id=TENANT) is not None
    assert await ex.resume(request_id=request_id, tenant_id=TENANT) is None
    assert store.fact_calls == []


async def test_missing_purger_is_a_failure_not_a_silent_success() -> None:
    ex = ForgetExecutor(
        store=FakeStore(),
        vectors=None,
        requests=FakeRequestLog(),
        audit=FakeAudit(),
        clock=FixedClock(),
    )

    outcome = await ex.execute(request(), tenant_id=TENANT)

    assert ForgetTarget.VECTOR_INDEX.value in outcome.failed_targets


def test_fragments_skip_implausibly_long_values() -> None:
    """太长的"值"不像实体名，多半是抽取跑偏；拿它做文本匹配会误删大量消息。"""
    fragments = _fragments_of(
        ["成都", "摄影、爬山", "这是一段明显超过实体名长度的句子不应该被当作匹配片段"]
    )

    assert fragments == ("成都", "摄影", "爬山")


# ------------------------------------------------------------ 请求与审计


async def test_request_log_records_pending_then_completed() -> None:
    """先登记 pending、逐目标落进度、最后关单。

    多存储之间没有分布式事务，崩溃时留在 pending 才是诚实的信号。
    """
    ex, _, _, requests, _ = executor()

    await ex.execute(request(), tenant_id=TENANT, requested_by="wxid_user")

    assert requests.opened[0][0] == TENANT
    assert requests.marks, "每完成一个目标都要落一次进度"
    # 不适用范围**不写进** completed_targets：那个列的含义是"真做完了"。
    assert all(item not in requests.marks[-1] for item in ("graph_projection", "summary", "cache"))
    assert requests.closed == [("completed", NOW)]


async def test_audit_never_stores_the_forgotten_content() -> None:
    """审计是"记住了什么被删"，不是删掉的备份。留了内容等于没删。"""
    ex, _, _, _, audit = executor()

    await ex.execute(request(), tenant_id=TENANT, requested_by="wxid_user")

    entry = audit.entries[0]
    serialized = repr(entry.detail)
    assert "成都" not in serialized
    assert "摄影" not in serialized
    assert entry.action == "memory_forgotten"
    assert entry.detail["deleted_facts"] == 2
    assert entry.target_id == IDENTITY
    assert entry.actor_id == "wxid_user"


async def test_single_target_failure_does_not_skip_the_rest() -> None:
    """一个目标炸了，其余目标仍要继续清。中途放弃等于部分数据永远删不掉。"""
    ex, _, _, _, _ = executor(store=FakeStore(error=RuntimeError("boom")))

    outcome = await ex.execute(request(), tenant_id=TENANT)

    assert outcome.status == "partial"
    assert set(outcome.failed_targets) == {
        ForgetTarget.COMMITMENT.value,
        ForgetTarget.STRUCTURED_FACT.value,
        ForgetTarget.FACT_HISTORY.value,
        ForgetTarget.PENDING_CANDIDATE.value,
        ForgetTarget.VECTOR_INDEX.value,
    }
    # 全部情节删除不依赖事实值；向量无法确认来源，不能冒报完成。
    assert ForgetTarget.EPISODE.value in outcome.completed_targets


def test_protocol_is_satisfied_by_both_fakes() -> None:
    """Port 是结构型的：实现方不需要 import 声明方。"""
    assert isinstance(FakeVectors(), VectorPurger)
