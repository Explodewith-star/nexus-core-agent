"""Conversation-local commitment memory with explicit confirmation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from nexus.modules.knowledge.application.ports import CommitmentRepository, IdentityResolver
from nexus.modules.knowledge.domain.commitment import Commitment, CommitmentStatus
from nexus.modules.knowledge.domain.taxonomy import contains_forbidden, redact

_RECORD_CUES = ("记住", "记一下", "记着", "帮我记")
_OBLIGATION_CUES = ("欠", "答应", "说好", "约好", "承诺", "请客")
_CONFIRM_WORDS = frozenset({"确认", "确定", "好", "好的", "可以", "嗯"})
_CANCEL_WORDS = frozenset({"取消", "不用", "不用了", "算了", "别记", "不"})
_QUERY_WORDS = ("谁欠", "谁答应", "谁请", "有哪些承诺", "记了哪些")
_NORMALIZE = re.compile(r"[\s,.!?。！？，、~…]+")
_RECORD_PREFIX = re.compile(r"^(?:记住|记一下|记着|帮我记)\s*[：:]?\s*")
_COMPLETE_PREFIX = re.compile(r"^(?:结清|完成承诺|标记承诺完成)\s*[：:]?\s*")
_CANCEL_OPEN = re.compile(r"撤销承诺\s+(commitment_[a-z0-9]+)[。！!]?$")
_RECORD_BODY = re.compile(
    r"(?P<debtor>[^，,：:]{1,80}?)\s*欠\s*"
    r"(?P<creditor>[^，,：:]{1,80}?)\s*[：:]\s*"
    r"(?P<obligation>[^，,。；;!?！？]{2,100})[。]?"
)
_MAX_OBLIGATION_CHARS = 100
_MAX_PARTY_CHARS = 80


@dataclass(frozen=True, kw_only=True)
class CommitmentIntercept:
    reply: str
    action: str


@dataclass(frozen=True, kw_only=True)
class _Proposal:
    debtor_ref: str
    creditor_ref: str
    obligation: str
    quote: str


class CommitmentMemory:
    """Persists only explicit, confirmed promises and keeps them in their source conversation."""

    def __init__(
        self,
        *,
        repository: CommitmentRepository,
        identity: IdentityResolver,
        agent_channel_user_id: str,
        confirmation_ttl_seconds: int = 600,
    ) -> None:
        self._repository = repository
        self._identity = identity
        self._agent_channel_user_id = agent_channel_user_id
        self._ttl = timedelta(seconds=confirmation_ttl_seconds)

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
    ) -> CommitmentIntercept | None:
        body = text.strip()
        if not body:
            return None
        normalized = _normalize(body).casefold()
        cancel_open = _CANCEL_OPEN.fullmatch(body)
        if cancel_open is not None:
            identifier = cancel_open.group(1)
            records = await self._repository.list_open(
                tenant_id=tenant_id, conversation_id=conversation_id
            )
            owns_record = any(
                record.commitment_id == identifier
                and record.created_by_channel_user_id == channel_user_id
                for record in records
            )
            changed = owns_record and await self._repository.cancel(
                commitment_id=identifier,
                created_by_channel_user_id=channel_user_id,
                at=at,
                expected_status=CommitmentStatus.OPEN,
            )
            return CommitmentIntercept(
                reply="已撤销这项承诺。" if changed else "这项承诺不可撤销或已结束。",
                action="commitment_cancelled" if changed else "commitment_cancel_unavailable",
            )
        is_confirmation = normalized in _CONFIRM_WORDS
        is_cancellation = normalized in _CANCEL_WORDS
        is_query = any(word in body for word in _QUERY_WORDS)
        is_completion_request = _COMPLETE_PREFIX.match(body) is not None
        is_record_request = any(cue in body for cue in _RECORD_CUES) and any(
            cue in body for cue in _OBLIGATION_CUES
        )
        if not (
            is_confirmation
            or is_cancellation
            or is_query
            or is_record_request
            or is_completion_request
        ):
            return None

        identity_id = await self._identity.resolve(
            tenant_id=tenant_id,
            channel_type=channel_type,
            channel_instance_id=channel_instance_id,
            channel_user_id=channel_user_id,
            seen_at=at,
        )
        pending = await self._repository.find_pending(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            created_by_channel_user_id=channel_user_id,
        )
        if pending is not None:
            decision = await self._resolve_pending(pending, normalized, at)
            if decision is not None:
                return decision

        if is_query:
            return await self._answer_query(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                channel_user_id=channel_user_id,
                body=body,
            )
        if is_completion_request:
            return await self._complete_record(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                channel_user_id=channel_user_id,
                source_message_id=source_message_id,
                text=body,
                at=at,
            )
        if not is_record_request:
            return None
        proposal = _parse_proposal(body)
        if proposal is None:
            return CommitmentIntercept(
                reply=(
                    "我还没记账。为避免记错，请按这个格式发："
                    "“记一下：谁欠谁：具体事项”。我会先复述给你确认。"
                ),
                action="commitment_needs_details",
            )
        debtor_id, debtor_label = _resolve_party(
            proposal.debtor_ref,
            channel_user_id=channel_user_id,
            agent_channel_user_id=self._agent_channel_user_id,
            quote=proposal.quote,
        )
        creditor_id, creditor_label = _resolve_party(
            proposal.creditor_ref,
            channel_user_id=channel_user_id,
            agent_channel_user_id=self._agent_channel_user_id,
            quote=proposal.quote,
        )
        if (
            debtor_label is None
            or creditor_label is None
            or contains_forbidden(debtor_label)
            or contains_forbidden(creditor_label)
            or contains_forbidden(proposal.obligation)
        ):
            return CommitmentIntercept(
                reply="我还没记账；双方或事项不明确，或包含不适合保存的信息。请改成清楚、简短的记录。",
                action="commitment_needs_details",
            )

        record = Commitment(
            commitment_id=f"commitment_{uuid4().hex}",
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            conversation_id=conversation_id,
            created_by_identity_id=identity_id,
            created_by_channel_user_id=channel_user_id,
            debtor_channel_user_id=debtor_id or None,
            debtor_label=debtor_label,
            creditor_channel_user_id=creditor_id or None,
            creditor_label=creditor_label,
            obligation=proposal.obligation,
            source_message_id=source_message_id,
            source_quote=redact(proposal.quote),
            status=CommitmentStatus.AWAITING_CONFIRMATION,
            requested_at=at,
        )
        saved = await self._repository.add_proposal(record)
        return CommitmentIntercept(
            reply=_confirmation_text(saved),
            action="commitment_confirmation_requested",
        )

    async def owned_page(
        self, *, tenant_id: str, conversation_id: str, channel_user_id: str, offset: int, limit: int
    ) -> tuple[str, ...]:
        rows = await self._repository.list_open(
            tenant_id=tenant_id, conversation_id=conversation_id
        )
        owned = [row for row in rows if row.created_by_channel_user_id == channel_user_id]
        return tuple(
            f"{row.obligation[:28]} · {row.requested_at.date()} · {row.commitment_id}"
            for row in owned[offset : offset + limit]
        )

    async def describe(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        channel_user_id: str,
    ) -> str:
        records = await self._repository.list_open(
            tenant_id=tenant_id, conversation_id=conversation_id
        )
        if not records:
            return ""
        lines = ["已确认的承诺记录（仅当前会话；记录是用户确认保存的说法，不代表系统核实过）："]
        lines.extend(
            _render_commitment(
                item,
                channel_user_id=channel_user_id,
                agent_channel_user_id=self._agent_channel_user_id,
            )
            for item in records
        )
        return "\n".join(lines)

    async def source_references(self, *, tenant_id: str, conversation_id: str) -> tuple[str, ...]:
        records = await self._repository.list_open(
            tenant_id=tenant_id, conversation_id=conversation_id
        )
        return tuple(
            sorted(
                {
                    ref
                    for item in records
                    for ref in (
                        f"commitment:{item.commitment_id}",
                        f"msg:{item.source_message_id}",
                    )
                }
            )
        )

    async def _resolve_pending(
        self, pending: Commitment, normalized: str, at: datetime
    ) -> CommitmentIntercept | None:
        if at - pending.requested_at > self._ttl:
            await self._repository.cancel(
                commitment_id=pending.commitment_id,
                created_by_channel_user_id=pending.created_by_channel_user_id,
                at=at,
            )
            if normalized in _CONFIRM_WORDS:
                return CommitmentIntercept(
                    reply="这次确认已过期，没有记录。需要的话请重新说“记一下……”。",
                    action="commitment_confirmation_expired",
                )
            return None
        if normalized in _CANCEL_WORDS:
            await self._repository.cancel(
                commitment_id=pending.commitment_id,
                created_by_channel_user_id=pending.created_by_channel_user_id,
                at=at,
            )
            return CommitmentIntercept(
                reply="取消了，这条承诺没有记入。",
                action="commitment_cancelled",
            )
        if normalized not in _CONFIRM_WORDS:
            return None
        confirmed = await self._repository.confirm(
            commitment_id=pending.commitment_id,
            created_by_channel_user_id=pending.created_by_channel_user_id,
            at=at,
        )
        if confirmed is None:
            return CommitmentIntercept(
                reply="我没能确认这条记录是否写入成功，请稍后检查后再试。",
                action="commitment_confirmation_failed",
            )
        return CommitmentIntercept(
            reply="记好了。这条承诺只在当前会话里使用。",
            action="commitment_recorded",
        )

    async def _answer_query(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        channel_user_id: str,
        body: str,
    ) -> CommitmentIntercept:
        records = await self._repository.list_open(
            tenant_id=tenant_id, conversation_id=conversation_id
        )
        asks_about_agent = "欠你" in body or "答应你" in body or "请你" in body
        target_id = self._agent_channel_user_id if asks_about_agent else channel_user_id
        relevant = tuple(
            item
            for item in records
            if item.creditor_channel_user_id == target_id
            or (
                item.creditor_channel_user_id is None
                and item.creditor_label.casefold() in {"我", "speaker"}
                and target_id == channel_user_id
            )
        )
        if not relevant:
            return CommitmentIntercept(
                reply="这个会话里还没有已确认的相关承诺记录；我不会把玩笑或随口一说当成欠账。",
                action="commitment_none_found",
            )
        lines = ["这个会话里确认过的记录："]
        lines.extend(
            _render_commitment(
                item,
                channel_user_id=channel_user_id,
                agent_channel_user_id=self._agent_channel_user_id,
            )
            + (
                f" · {item.commitment_id}"
                if item.created_by_channel_user_id == channel_user_id
                else ""
            )
            for item in relevant
        )
        return CommitmentIntercept(
            reply="\n".join(lines),
            action="commitment_listed",
        )

    async def _complete_record(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        channel_user_id: str,
        source_message_id: str,
        text: str,
        at: datetime,
    ) -> CommitmentIntercept:
        proposal = _parse_proposal(text, prefix=_COMPLETE_PREFIX)
        if proposal is None:
            return CommitmentIntercept(
                reply="没有更新记录。请按“结清：谁欠谁：具体事项”写清楚。",
                action="commitment_completion_needs_details",
            )
        debtor_id, debtor_label = _resolve_party(
            proposal.debtor_ref,
            channel_user_id=channel_user_id,
            agent_channel_user_id=self._agent_channel_user_id,
            quote=proposal.quote,
        )
        creditor_id, creditor_label = _resolve_party(
            proposal.creditor_ref,
            channel_user_id=channel_user_id,
            agent_channel_user_id=self._agent_channel_user_id,
            quote=proposal.quote,
        )
        if (
            debtor_label is None
            or creditor_label is None
            or contains_forbidden(debtor_label)
            or contains_forbidden(creditor_label)
            or contains_forbidden(proposal.obligation)
        ):
            return CommitmentIntercept(
                reply="没有更新记录；双方或事项不明确。",
                action="commitment_completion_needs_details",
            )
        records = await self._repository.list_open(
            tenant_id=tenant_id, conversation_id=conversation_id
        )
        matching = tuple(
            item
            for item in records
            if item.created_by_channel_user_id == channel_user_id
            and item.debtor_channel_user_id == (debtor_id or None)
            and item.debtor_label == debtor_label
            and item.creditor_channel_user_id == (creditor_id or None)
            and item.creditor_label == creditor_label
            and item.obligation == proposal.obligation
        )
        if len(matching) != 1:
            return CommitmentIntercept(
                reply=(
                    "没有找到唯一匹配的待履行记录，所以没有修改。"
                    if not matching
                    else "有多条记录符合；请补充事项，避免结错账。"
                ),
                action="commitment_completion_not_found",
            )
        completed = await self._repository.complete(
            commitment_id=matching[0].commitment_id,
            created_by_channel_user_id=channel_user_id,
            completion_message_id=source_message_id,
            completion_quote=redact(proposal.quote),
            at=at,
        )
        if completed is None:
            return CommitmentIntercept(
                reply="没有更新记录，请重新查看后再试。",
                action="commitment_completion_failed",
            )
        return CommitmentIntercept(
            reply="这条承诺已标记完成。",
            action="commitment_completed",
        )


def _parse_proposal(text: str, *, prefix: re.Pattern[str] = _RECORD_PREFIX) -> _Proposal | None:
    match = prefix.match(text)
    if match is None:
        return None
    content = text[match.end() :].strip()
    parsed = _RECORD_BODY.fullmatch(content)
    if parsed is None:
        return None
    debtor = parsed.group("debtor").strip()
    creditor = parsed.group("creditor").strip()
    obligation = parsed.group("obligation").strip()
    quote = content
    if (
        not debtor
        or not creditor
        or not obligation
        or len(debtor) > _MAX_PARTY_CHARS
        or len(creditor) > _MAX_PARTY_CHARS
        or len(obligation) > _MAX_OBLIGATION_CHARS
    ):
        return None
    return _Proposal(
        debtor_ref=debtor,
        creditor_ref=creditor,
        obligation=obligation,
        quote=quote,
    )


def _resolve_party(
    value: str,
    *,
    channel_user_id: str,
    agent_channel_user_id: str,
    quote: str,
) -> tuple[str, str | None]:
    normalized = value.casefold()
    if normalized in {"speaker", "我"} and "我" in quote:
        return channel_user_id, "发言人"
    if normalized in {"agent", "你"} and "你" in quote:
        return agent_channel_user_id, "鲸鱼宝宝"
    if len(value) <= _MAX_PARTY_CHARS and value in quote:
        return "", value
    return "", None


def _party_name(
    party_channel_user_id: str | None,
    label: str,
    current_user_id: str,
    agent_id: str,
) -> str:
    if party_channel_user_id == current_user_id:
        return "你"
    if party_channel_user_id == agent_id:
        return "我"
    return label


def _render_commitment(
    item: Commitment, *, channel_user_id: str, agent_channel_user_id: str
) -> str:
    debtor = _party_name(
        item.debtor_channel_user_id,
        item.debtor_label,
        channel_user_id,
        agent_channel_user_id,
    )
    creditor = _party_name(
        item.creditor_channel_user_id,
        item.creditor_label,
        channel_user_id,
        agent_channel_user_id,
    )
    return f"- {debtor} 欠 {creditor}：{item.obligation}"


def _normalize(text: str) -> str:
    return _NORMALIZE.sub("", text).casefold()


def _confirmation_text(record: Commitment) -> str:
    debtor = record.debtor_label
    creditor = record.creditor_label
    return (
        "我准备只在当前会话记下这条承诺，请核对：\n"
        f"「{record.source_quote}」\n"
        f"{debtor} 欠 {creditor}：{record.obligation}\n"
        "回复“确认”保存，回复“取消”放弃；确认前不会作为记忆使用。"
    )
