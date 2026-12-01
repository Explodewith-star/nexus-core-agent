from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from nexus.modules.knowledge.application.commitment_memory import (
    CommitmentIntercept,
    CommitmentMemory,
)
from nexus.modules.knowledge.application.ports import IdentityResolver
from nexus.modules.knowledge.domain.commitment import Commitment, CommitmentStatus

NOW = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)


class FakeIdentity(IdentityResolver):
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
        return f"identity:{channel_user_id}"


@dataclass
class FakeCommitmentRepository:
    rows: list[Commitment] = field(default_factory=list)

    async def find_pending(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
        created_by_channel_user_id: str,
    ) -> Commitment | None:
        return next(
            (
                item
                for item in reversed(self.rows)
                if item.tenant_id == tenant_id
                and item.conversation_id == conversation_id
                and item.created_by_channel_user_id == created_by_channel_user_id
                and item.status is CommitmentStatus.AWAITING_CONFIRMATION
            ),
            None,
        )

    async def add_proposal(self, commitment: Commitment) -> Commitment:
        self.rows.append(commitment)
        return commitment

    async def confirm(
        self, *, commitment_id: str, created_by_channel_user_id: str, at: datetime
    ) -> Commitment | None:
        for index, item in enumerate(self.rows):
            if (
                item.commitment_id == commitment_id
                and item.created_by_channel_user_id == created_by_channel_user_id
                and item.status is CommitmentStatus.AWAITING_CONFIRMATION
            ):
                confirmed = replace(item, status=CommitmentStatus.OPEN, confirmed_at=at)
                self.rows[index] = confirmed
                return confirmed
        return None

    async def cancel(
        self,
        *,
        commitment_id: str,
        created_by_channel_user_id: str,
        at: datetime,
        expected_status: CommitmentStatus = CommitmentStatus.AWAITING_CONFIRMATION,
    ) -> bool:
        for index, item in enumerate(self.rows):
            if (
                item.commitment_id == commitment_id
                and item.created_by_channel_user_id == created_by_channel_user_id
                and item.status is expected_status
            ):
                self.rows[index] = replace(item, status=CommitmentStatus.CANCELLED)
                return True
        return False

    async def complete(
        self,
        *,
        commitment_id: str,
        created_by_channel_user_id: str,
        completion_message_id: str,
        completion_quote: str,
        at: datetime,
    ) -> Commitment | None:
        for index, item in enumerate(self.rows):
            if (
                item.commitment_id == commitment_id
                and item.created_by_channel_user_id == created_by_channel_user_id
                and item.status is CommitmentStatus.OPEN
            ):
                completed = replace(
                    item,
                    status=CommitmentStatus.COMPLETED,
                    completed_at=at,
                    completion_message_id=completion_message_id,
                    completion_quote=completion_quote,
                )
                self.rows[index] = completed
                return completed
        return None

    async def list_open(self, *, tenant_id: str, conversation_id: str) -> Sequence[Commitment]:
        return tuple(
            item
            for item in self.rows
            if item.tenant_id == tenant_id
            and item.conversation_id == conversation_id
            and item.status is CommitmentStatus.OPEN
        )


def memory(repository: FakeCommitmentRepository) -> CommitmentMemory:
    return CommitmentMemory(
        repository=repository,
        identity=FakeIdentity(),
        agent_channel_user_id="wxid_agent",
    )


async def test_commitment_is_pending_until_the_same_author_confirms() -> None:
    repository = FakeCommitmentRepository()
    service = memory(repository)
    text = "记一下：小王欠我：一顿饭"

    requested = await service.intercept(
        tenant_id="t1",
        workspace_id="w1",
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        channel_user_id="wxid_author",
        conversation_id="group@chatroom",
        source_message_id="group@chatroom:12",
        text=text,
        at=NOW,
    )

    assert requested is not None
    assert requested.action == "commitment_confirmation_requested"
    assert "确认" in requested.reply
    assert "当前会话" in requested.reply
    assert repository.rows[0].status is CommitmentStatus.AWAITING_CONFIRMATION
    assert repository.rows[0].debtor_label == "小王"
    assert repository.rows[0].creditor_channel_user_id == "wxid_author"
    assert repository.rows[0].obligation == "一顿饭"
    assert repository.rows[0].source_message_id == "group@chatroom:12"
    assert (
        await service.describe(
            tenant_id="t1", conversation_id="group@chatroom", channel_user_id="wxid_author"
        )
        == ""
    )

    confirmed = await service.intercept(
        tenant_id="t1",
        workspace_id="w1",
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        channel_user_id="wxid_author",
        conversation_id="group@chatroom",
        source_message_id="group@chatroom:13",
        text="确认",
        at=NOW + timedelta(seconds=1),
    )

    assert confirmed is not None
    assert confirmed.action == "commitment_recorded"
    context = await service.describe(
        tenant_id="t1", conversation_id="group@chatroom", channel_user_id="wxid_author"
    )
    assert "小王 欠 你：一顿饭" in context
    assert "仅当前会话" in context
    assert "不代表系统核实过" in context

    completed = await service.intercept(
        tenant_id="t1",
        workspace_id="w1",
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        channel_user_id="wxid_author",
        conversation_id="group@chatroom",
        source_message_id="group@chatroom:14",
        text="结清：小王欠我：一顿饭",
        at=NOW + timedelta(seconds=2),
    )
    assert completed is not None
    assert completed.action == "commitment_completed"
    assert tuple(item.status for item in repository.rows) == (CommitmentStatus.COMPLETED,)
    assert repository.rows[0].completion_message_id == "group@chatroom:14"
    assert (
        await service.describe(
            tenant_id="t1", conversation_id="group@chatroom", channel_user_id="wxid_author"
        )
        == ""
    )


async def test_confirmed_commitment_can_only_be_revoked_by_its_author_in_that_chat() -> None:
    repository = FakeCommitmentRepository()
    service = memory(repository)

    async def send(
        text: str, actor: str, conversation: str, seq: int
    ) -> CommitmentIntercept | None:
        return await service.intercept(
            tenant_id="t1",
            workspace_id="w1",
            channel_type="wechat_desktop",
            channel_instance_id="wx-1",
            channel_user_id=actor,
            conversation_id=conversation,
            source_message_id=f"{conversation}:{seq}",
            text=text,
            at=NOW + timedelta(seconds=seq),
        )

    room = "group@chatroom"
    await send("记一下：小王欠我：一顿饭", "wxid_author", room, 1)
    await send("确认", "wxid_author", room, 2)
    command = f"撤销承诺 {repository.rows[0].commitment_id}"
    assert await send(command, "wxid_other", room, 3)
    assert await send(command, "wxid_author", "another-room", 4)
    assert repository.rows[0].status is CommitmentStatus.OPEN
    cancelled = await send(command, "wxid_author", room, 5)
    assert cancelled is not None and cancelled.action == "commitment_cancelled"
    assert repository.rows[0].status.value == CommitmentStatus.CANCELLED.value


async def test_commitment_request_requires_an_unambiguous_explicit_format() -> None:
    repository = FakeCommitmentRepository()
    service = memory(repository)

    result = await service.intercept(
        tenant_id="t1",
        workspace_id=None,
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        channel_user_id="wxid_author",
        conversation_id="direct",
        source_message_id="direct:1",
        text="记一下小王欠我一顿饭",
        at=NOW,
    )

    assert result is not None
    assert result.action == "commitment_needs_details"
    assert repository.rows == []


async def test_another_group_member_cannot_confirm_the_request() -> None:
    repository = FakeCommitmentRepository()
    service = memory(repository)
    await service.intercept(
        tenant_id="t1",
        workspace_id=None,
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        channel_user_id="wxid_author",
        conversation_id="group@chatroom",
        source_message_id="group@chatroom:1",
        text="记一下：小王欠我：一顿饭",
        at=NOW,
    )

    result = await service.intercept(
        tenant_id="t1",
        workspace_id=None,
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        channel_user_id="wxid_other",
        conversation_id="group@chatroom",
        source_message_id="group@chatroom:2",
        text="确认",
        at=NOW + timedelta(seconds=1),
    )

    assert result is None
    assert repository.rows[0].status is CommitmentStatus.AWAITING_CONFIRMATION


async def test_expired_confirmation_does_not_open_the_commitment() -> None:
    repository = FakeCommitmentRepository()
    service = memory(repository)
    await service.intercept(
        tenant_id="t1",
        workspace_id=None,
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        channel_user_id="wxid_author",
        conversation_id="group@chatroom",
        source_message_id="group@chatroom:1",
        text="记一下：小王欠我：一顿饭",
        at=NOW,
    )

    result = await service.intercept(
        tenant_id="t1",
        workspace_id=None,
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        channel_user_id="wxid_author",
        conversation_id="group@chatroom",
        source_message_id="group@chatroom:2",
        text="确认",
        at=NOW + timedelta(minutes=11),
    )

    assert result is not None
    assert result.action == "commitment_confirmation_expired"
    assert repository.rows[0].status is CommitmentStatus.CANCELLED


async def test_commitment_query_does_not_cross_conversation_scope() -> None:
    repository = FakeCommitmentRepository(
        rows=[
            Commitment(
                commitment_id="commitment-1",
                tenant_id="t1",
                workspace_id=None,
                conversation_id="other-group",
                created_by_identity_id="identity:wxid_author",
                created_by_channel_user_id="wxid_author",
                debtor_channel_user_id="wxid_other",
                debtor_label="小王",
                creditor_channel_user_id="wxid_author",
                creditor_label="发起人",
                obligation="一顿饭",
                source_message_id="other-group:1",
                source_quote="记一下：小王欠我：一顿饭",
                status=CommitmentStatus.OPEN,
                requested_at=NOW,
                confirmed_at=NOW,
            )
        ]
    )
    result = await memory(repository).intercept(
        tenant_id="t1",
        workspace_id=None,
        channel_type="wechat_desktop",
        channel_instance_id="wx-1",
        channel_user_id="wxid_author",
        conversation_id="current-group",
        source_message_id="current-group:1",
        text="谁欠我饭？",
        at=NOW,
    )

    assert result is not None
    assert result.action == "commitment_none_found"
    assert "小王" not in result.reply


async def test_commitment_source_references_match_open_prompt_records() -> None:
    repository = FakeCommitmentRepository(
        rows=[
            Commitment(
                commitment_id="commitment-1",
                tenant_id="t1",
                workspace_id=None,
                conversation_id="current-group",
                created_by_identity_id="identity:wxid_author",
                created_by_channel_user_id="wxid_author",
                debtor_channel_user_id="wxid_other",
                debtor_label="小王",
                creditor_channel_user_id="wxid_author",
                creditor_label="发起人",
                obligation="一顿饭",
                source_message_id="current-group:1",
                source_quote="记一下：小王欠我：一顿饭",
                status=CommitmentStatus.OPEN,
                requested_at=NOW,
                confirmed_at=NOW,
            )
        ]
    )

    refs = await memory(repository).source_references(
        tenant_id="t1", conversation_id="current-group"
    )

    assert refs == ("commitment:commitment-1", "msg:current-group:1")
