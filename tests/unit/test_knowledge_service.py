"""授知服务的编排行为（D1/D2）。

用内存替身跑，因为这里要验的是**跨会话能不能用、分寸拦不拦得住**，
而不是 SQL 怎么写的（那由集成测试守）。用户原话：
「教她一段话，还是不能共享到别的聊天」——这条就是下面第一个用例。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nexus.modules.conversation.application.knowledge import (
    KnowledgeConfig,
    KnowledgeService,
    asks_to_recite,
)
from nexus.modules.conversation.application.ports import PendingMessage
from nexus.modules.conversation.domain.knowledge import (
    Consent,
    KnowledgeEntry,
    KnowledgeKind,
    LockState,
)
from nexus.modules.conversation.domain.value_objects import ConversationKind

NOW = datetime(2026, 11, 17, 11, 1, tzinfo=UTC)


class FakeStore:
    def __init__(self) -> None:
        self.rows: list[KnowledgeEntry] = []
        self.fail = False

    async def supersede_and_add(self, entry: KnowledgeEntry) -> None:
        if self.fail:
            raise RuntimeError("db down")
        self.rows = [row if row.topic != entry.topic else _close(row, entry) for row in self.rows]
        self.rows.append(entry)

    async def active(
        self, *, tenant_id: str, channel_instance_id: str, agent_id: str, limit: int = 20
    ) -> Sequence[KnowledgeEntry]:
        # 与真实仓储同一契约：按 valid_from 降序（最新的在前）。
        live = [row for row in self.rows if row.valid_to is None]
        live.sort(key=lambda row: row.valid_from, reverse=True)
        return tuple(live[:limit])

    async def matching(
        self,
        *,
        tenant_id: str,
        channel_instance_id: str,
        agent_id: str,
        text: str,
        limit: int = 5,
    ) -> Sequence[KnowledgeEntry]:
        hits = [
            row
            for row in self.rows
            if row.valid_to is None
            and (row.topic in text or row.topic[:4] in text or row.body[:8] in text)
        ]
        return tuple(hits[:limit])

    async def set_lock(self, *, knowledge_id: str, lock_state: LockState, consent: Consent) -> None:
        self.rows = [
            replace(row, lock_state=lock_state, consent=consent)
            if row.knowledge_id == knowledge_id
            else row
            for row in self.rows
        ]

    async def forget_by_source(self, *, tenant_id: str, source_message_id: str) -> int:
        return 0


def _close(row: KnowledgeEntry, new: KnowledgeEntry) -> KnowledgeEntry:
    return replace(row, valid_to=new.valid_from)


async def test_enhancement_can_retry_deriving_a_fact_from_a_committed_teaching() -> None:
    store = FakeStore()
    saved = await teach(service(store), "我教你一段话：这是用来验证原文保存的内容")
    assert saved is not None
    entry = replace(saved, body="我是高贵的龙王大人")
    calls: list[dict[str, Any]] = []

    class Sources:
        async def fact_sources(
            self, item: PendingMessage, *, agent_id: str
        ) -> Sequence[tuple[KnowledgeEntry, str]]:
            assert item.message_id == "m1"
            return ((entry, "需要你记住我永劫无间的段位"),)

    class Recorder:
        async def record_fact(self, **kwargs: Any) -> bool:
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError("temporary write failure")
            return True

    worker = KnowledgeService(
        store,
        agent_id="agent",
        forbidden=lambda _: False,
        config=KnowledgeConfig(enabled=True),
        facts=Recorder(),
        fact_source=Sources(),
    )
    item = PendingMessage(
        message_id="m1",
        conversation_id="conv-dm",
        tenant_id="t1",
        workspace_id=None,
        channel_type="wechat_desktop",
        channel_instance_id="w1",
        conversation_kind=ConversationKind.DIRECT,
        sender_channel_user_id="wxid_owner",
        occurred_at=NOW,
        content={},
    )
    with pytest.raises(RuntimeError, match="temporary write failure"):
        await worker.repair_derived_facts(item, raise_on_failure=True)
    await worker.repair_derived_facts(item, raise_on_failure=True)
    assert calls[0] == calls[1]
    assert calls[1]["source_message_id"] == "m1"
    assert calls[1]["scope"] == "永劫无间"


def service(store: FakeStore, **config: Any) -> KnowledgeService:
    return KnowledgeService(
        store,
        agent_id="agent",
        forbidden=lambda text: "13800138000" in text,
        config=KnowledgeConfig(enabled=True, **config),
    )


async def teach(
    svc: KnowledgeService,
    text: str,
    *,
    conversation: str = "conv-dm",
    sender: str = "wxid_owner",
    message: str = "m1",
    at: datetime = NOW,
    quoted: str = "",
    quoted_message_id: str | None = None,
) -> KnowledgeEntry | None:
    return await svc.learn(
        tenant_id="t1",
        channel_instance_id="w1",
        conversation_id=conversation,
        sender_channel_user_id=sender,
        message_id=message,
        text=text,
        now=at,
        quoted=quoted,
        quoted_message_id=quoted_message_id,
    )


async def ask(
    svc: KnowledgeService,
    text: str,
    *,
    conversation: str = "conv-dm",
    sender: str = "wxid_owner",
    direct: bool = True,
) -> str:
    return await svc.block(
        tenant_id="t1",
        channel_instance_id="w1",
        conversation_id=conversation,
        sender_channel_user_id=sender,
        text=text,
        direct=direct,
    )


class TestCrossConversation:
    async def test_quote_taught_in_dm_is_usable_in_a_group(self) -> None:
        # 用户最在意的场景：私聊教的一段话，隔了半小时在群里问，她得背得出来。
        store = FakeStore()
        svc = service(store)
        await teach(svc, "我教你一段话：不是怕了，是懂了")
        block = await ask(svc, "不是怕了那句你还记得吗", conversation="group-1", direct=False)
        assert "不是怕了，是懂了" in block

    async def test_internal_knowledge_does_not_cross_into_another_conversation(self) -> None:
        # 别人说过的工作安排属于 internal：本会话能用，换会话先问一句。
        store = FakeStore()
        svc = service(store)
        await teach(svc, "记住这个：明天上午开会评审原型")
        assert "明天上午开会评审原型" in await ask(svc, "明天上午开会评审原型")
        blocked = await ask(svc, "明天上午开会评审原型", conversation="conv-other")
        # **正文一个字都不能出现**，但要告诉她"这句不能说"——什么都不给的话
        # 模型只能靠猜，而猜就是编。
        assert "明天上午开会评审原型" not in blocked
        assert "不能说" in blocked

    async def test_locked_knowledge_never_reaches_a_group(self) -> None:
        store = FakeStore()
        svc = service(store)
        await teach(svc, "记住这个：我工资八千")
        blocked = await ask(svc, "我工资八千的事", conversation="group-1", direct=False)
        assert "八千" not in blocked
        assert "不能说" in blocked

    async def test_secret_is_still_visible_to_the_person_who_taught_it_in_dm(self) -> None:
        store = FakeStore()
        svc = service(store)
        await teach(svc, "记住这个：我手机号 13800138000")
        assert "13800138000" in await ask(svc, "我手机号 13800138000")


class TestHandoff:
    async def test_body_can_come_from_the_quoted_message(self) -> None:
        """「引用一段诗 + 你给我记住吗」——教的就是被引用的那段。

        真机上用户就是这么教的（2026-11-17 13:23）。只看本条正文的话，
        正文为空，教了个空气，而她还会回一句"记住了"，比不回更糟。
        """
        store = FakeStore()
        svc = service(store)
        learned = await teach(
            svc,
            "你给我记住吗",
            quoted="床前明月光，疑是地上霜，举头望明月，低头思故乡",
            quoted_message_id="original-poem",
        )
        assert learned is not None
        assert learned.body.startswith("床前明月光")
        assert (learned.source_message_id, learned.instruction_message_id) == (
            "original-poem",
            "m1",
        )

    async def test_quoted_body_drops_its_own_instruction_tail(self) -> None:
        """被引用的那段话**自己带着指令尾行**时要剥掉。

        真机：13:43 对方引用自己 13:33 那条（诗 + 「记住这段…语录」）再问
        "背会了吗"，引用内容整段成了 body——她会连那句指令一起背出来。
        """
        store = FakeStore()
        svc = service(store)
        learned = await teach(
            svc,
            "我教你的这段背会了吗",
            quoted_message_id="original-poem",
            quoted=(
                "历经九十四次劫，劫云仍旧漫遮天。\n"
                "胸中魂光压众生，拳里剑气纵北原。\n"
                "\n"
                "记住这段十分正能量的仙尊语录"
            ),
        )
        assert learned is not None
        assert "记住这段" not in learned.body
        assert learned.body.endswith("拳里剑气纵北原。")

    async def test_recite_renders_only_one_piece(self) -> None:
        """索取原文时只给她最相关的一段。

        渲染两条时她会把两段拼成一段背出来，而用户只问了其中一段。
        """
        store = FakeStore()
        svc = service(store)
        await teach(svc, "记住这段语录：床前明月光，疑是地上霜", message="m1")
        await teach(
            svc,
            "记住这段语录：举头望明月，低头思故乡",
            message="m2",
            at=NOW + timedelta(minutes=1),
        )
        block = await ask(svc, "那段语录你背一下")
        assert "举头望明月" in block
        assert "床前明月光" not in block

    async def test_body_arriving_as_the_next_message_is_picked_up(self) -> None:
        # 真机上「我教你一段话」和正文是分开两条发的。
        store = FakeStore()
        svc = service(store)
        assert await teach(svc, "我教你一段话") is None
        learned = await teach(
            svc, "床前明月光，疑是地上霜，举头望明月", message="m2", at=NOW + timedelta(seconds=6)
        )
        assert learned is not None
        assert learned.body.startswith("床前明月光")

    async def test_short_reply_does_not_become_the_body(self) -> None:
        store = FakeStore()
        svc = service(store)
        await teach(svc, "我教你一段话")
        assert await teach(svc, "嗯嗯", message="m2", at=NOW + timedelta(seconds=4)) is None

    async def test_another_sender_cannot_fill_or_clear_pending_teaching(self) -> None:
        store = FakeStore()
        svc = service(store)
        await teach(svc, "我教你一段话", conversation="group", sender="alice")
        unrelated = await teach(
            svc,
            "这个周末我们一起出去爬山吧",
            conversation="group",
            sender="bob",
            message="bob-1",
        )
        assert unrelated is None
        learned = await teach(
            svc,
            "床前明月光，疑是地上霜，举头望明月",
            conversation="group",
            sender="alice",
            message="alice-2",
        )
        assert learned is not None
        assert [(entry.taught_by, entry.source_message_id) for entry in store.rows] == [
            ("alice", "alice-2")
        ]

    async def test_stale_pending_is_dropped(self) -> None:
        store = FakeStore()
        svc = service(store)
        await teach(svc, "我教你一段话")
        late = await teach(
            svc,
            "这是一段很长很长的话，但它已经不是教学内容了",
            message="m2",
            at=NOW + timedelta(seconds=600),
        )
        assert late is None


class TestVersioning:
    async def test_reteaching_the_same_topic_supersedes(self) -> None:
        # 同 topic 只有一条 ACTIVE：教第二次是"改口"，不是"多记住一条"。
        store = FakeStore()
        svc = service(store)
        await teach(svc, "记住这段话：九十四劫", message="m1")
        second = await teach(
            svc, "记住这段话：九十四劫", message="m2", at=NOW + timedelta(minutes=2)
        )
        assert second is not None
        assert second.version == 2
        assert len([row for row in store.rows if row.valid_to is None]) == 1


class TestRecitePreference:
    async def test_reciting_prefers_the_verbatim_entry(self) -> None:
        store = FakeStore()
        svc = service(store)
        await teach(svc, "记住这段话：九十四劫那段原话是这样的")
        await teach(svc, "以后你不许在群里提九十四劫", message="m2")
        block = await ask(svc, "九十四劫那段你背一下")
        assert "原话是这样的" in block
        assert "不许在群里提" not in block

    async def test_recite_without_naming_the_topic_falls_back_to_recent(self) -> None:
        # 真机上她要答的是「开头是什么」——问句里根本没有话题。
        store = FakeStore()
        svc = service(store)
        await teach(svc, "我教你一段话：床前明月光，疑是地上霜")
        block = await ask(svc, "那段你背一下")
        assert "床前明月光" in block

    async def test_recite_with_no_source_at_all_forbids_inventing(self) -> None:
        """一段都没有时**必须明说"没有"**，否则她会现编。

        2026-11-17 13:35 真机：用户说「来一段十分正能量的仙尊语录」，
        她答「世人皆求光，我便求光——逆着光走一百年，走出来的路自己会亮」。
        那不是任何她学过的东西，是她编的。
        """
        store = FakeStore()
        svc = service(store)
        block = await ask(svc, "来一段十分正能量的仙尊语录")
        assert "没有" in block
        assert "不许现编" in block

    def test_recite_markers(self) -> None:
        for text in (
            "那段你背一下",
            "来一段十分正能量的仙尊语录",
            "背那一段，历经九十四次劫开头的",
        ):
            assert asks_to_recite(text), text
        assert not asks_to_recite("今天吃什么")


class TestBatchTeaching:
    """**正文 + 指令分几条发**——真机上用户第三次抱怨"还是记不住"就是这个。

    2026-11-17 22:00 实录：
    ```
    13:56:27  因为困难多壮志，不教红尘惑坚心。      ← 正文，没有指令词
              今身暂且栖草头，他日狂歌踏山河。
    13:56:33  这段记好了                            ← 指令，没有正文
    13:56:39  是仙尊励志的语录                      ← 补充
    ```
    逐条看三条都不是教学，于是四行诗一条都没进库，而她还回了一句"记牢了"。
    """

    async def test_poem_then_instruction_then_note_is_stored_as_one_quote(self) -> None:
        store = FakeStore()
        svc = service(store)
        entry = await svc.learn_batch(
            tenant_id="t1",
            channel_instance_id="w1",
            conversation_id="conv-dm",
            sender_channel_user_id="wxid_owner",
            messages=(
                ("m1", "因为困难多壮志，不教红尘惑坚心。\n今身暂且栖草头，他日狂歌踏山河。", ""),
                ("m2", "这段记好了", ""),
                ("m3", "是仙尊励志的语录", ""),
            ),
            now=NOW,
        )
        assert entry is not None
        assert entry.kind is KnowledgeKind.QUOTE
        # 正文只取那段诗，**不能**把"这段记好了""是仙尊励志的语录"也吞进去。
        assert entry.body.startswith("因为困难多壮志")
        assert entry.body.endswith("他日狂歌踏山河。")
        assert "记好了" not in entry.body
        # 来源指向正文那条，不是指令那条。
        assert entry.source_message_id == "m1"

    async def test_pending_is_cleared_after_a_successful_batch(self) -> None:
        """配对成功之后不能再留着"待配对"标记。

        真机：一轮里先"我教你一段话"、正文、指令都处理完了，标记还挂着；
        下一条消息是**提问**「你还记得那段吗」，于是被当成"要背的正文"存进库
        （生产库里那条 11 字的 ``fact`` 就是这么来的）。
        """
        store = FakeStore()
        svc = service(store)
        entry = await svc.learn_batch(
            tenant_id="t1",
            channel_instance_id="w1",
            conversation_id="conv-dm",
            sender_channel_user_id="wxid_owner",
            messages=(
                ("m1", "因为困难多壮志，不教红尘惑坚心。", ""),
                ("m2", "这段记好了", ""),
            ),
            now=NOW,
        )
        assert entry is not None
        follow_up = await teach(
            svc, "这段你还记得吗？", message="m3", at=NOW + timedelta(seconds=30)
        )
        assert follow_up is None
        assert all("记得吗" not in row.body for row in store.rows)

    async def test_question_never_becomes_the_body(self) -> None:
        store = FakeStore()
        svc = service(store)
        await teach(svc, "我教你一段话")
        asked = await teach(
            svc, "你还记得我教你的那段话吗？", message="m2", at=NOW + timedelta(seconds=5)
        )
        assert asked is None
        assert store.rows == []

    async def test_plain_chat_batch_teaches_nothing(self) -> None:
        store = FakeStore()
        svc = service(store)
        entry = await svc.learn_batch(
            tenant_id="t1",
            channel_instance_id="w1",
            conversation_id="conv-dm",
            sender_channel_user_id="wxid_owner",
            messages=(("m1", "晚上吃啥", ""), ("m2", "随便", ""), ("m3", "行", "")),
            now=NOW,
        )
        assert entry is None
        assert store.rows == []


class TestFailureModes:
    async def test_disabled_service_is_inert(self) -> None:
        store = FakeStore()
        svc = KnowledgeService(
            store,
            agent_id="agent",
            forbidden=lambda text: False,
            config=KnowledgeConfig(enabled=False),
        )
        assert await teach(svc, "记住这段话：床前明月光") is None
        assert await ask(svc, "床前明月光") == ""

    async def test_store_failure_does_not_raise(self) -> None:
        # 授知是增强项：写不进去最多"她没记住"，不该让她因此不回消息。
        store = FakeStore()
        store.fail = True
        svc = service(store)
        assert await teach(svc, "记住这段话：床前明月光") is None

    async def test_match_failure_degrades_to_empty_block(self) -> None:
        class Broken(FakeStore):
            async def matching(self, **kwargs: object) -> Sequence[KnowledgeEntry]:
                raise RuntimeError("db down")

        svc = service(Broken())
        assert await ask(svc, "随便问问") == ""


@pytest.mark.parametrize(
    ("text", "expected_kind"),
    [("记住这段话：床前明月光", "quote"), ("你答应我明天叫我：别赖床", "promise")],
)
async def test_kind_is_recorded(text: str, expected_kind: str) -> None:
    store = FakeStore()
    svc = service(store)
    learned = await teach(svc, text)
    assert learned is not None
    assert learned.kind.value == expected_kind
