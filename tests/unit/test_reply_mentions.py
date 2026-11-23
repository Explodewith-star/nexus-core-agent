"""真 @ 的决策侧：名字 → 身份解析、协议字段、提示词约束。

这一组用例守的是"她 @ 的人和她说的人是同一个"：
模型只给名字，身份由代码按名单解析，解析不成就**不发 @**（但回复照发）。
真机事故：她先答「能艾特，要我把他叫出来吗」，被追五次后改口
「我艾特不了人，手没这权限」——两句都是模型在替一个不存在的功能编台词。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from nexus.modules.conversation.application.prompt import StableBlocks
from nexus.modules.conversation.application.reply import (
    GenerateReplyCommand,
    ReplyGenerationConfig,
    ReplyGenerator,
    _resolve_mention,
)
from nexus.modules.conversation.domain.participation import (
    ParticipationDecision,
    ParticipationReason,
)
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.shared.application.llm import LlmProvider, LlmRequest, LlmResponse, LlmUsage
from nexus.shared.application.result import Ok

NOW = datetime(2026, 11, 23, 22, 0, tzinfo=UTC)
STABLE = StableBlocks(rules="你是群聊助手。", persona="人格：大鲸鱼。", tool_contract="工具：none")
USAGE = LlmUsage(input_tokens=900, cached_tokens=800, output_tokens=30)

CANDIDATES = (("李孬蛋", "wxid_vjxd2y9fhbd422"), ("茶云", "wxid_r9m1r3nxuw8e22"))


class FakeClock:
    def now(self) -> datetime:
        return NOW


class FakeLlm:
    def __init__(self, outcome: str) -> None:
        self._outcome = outcome
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        return LlmResponse(
            text=self._outcome,
            model=request.model,
            usage=USAGE,
            finish_reason="stop",
            latency_ms=42,
        )


def command(*, candidates: tuple[tuple[str, str], ...] = CANDIDATES) -> GenerateReplyCommand:
    return GenerateReplyCommand(
        conversation_id="c1",
        message=IncomingMessage(
            message_id="m1",
            sender_channel_user_id="u1",
            occurred_at=NOW,
            channel_sequence=1,
        ),
        decision=ParticipationDecision(
            should_reply=True,
            reason=ParticipationReason.DIRECT_MENTION,
            message_id="m1",
            estimated_cost=5,
            confidence=1.0,
        ),
        stable=STABLE,
        message_text="把李孬蛋艾特出来",
        mention_candidates=candidates,
    )


def generator(llm: LlmProvider) -> ReplyGenerator:
    return ReplyGenerator(llm, FakeClock(), ReplyGenerationConfig(model="deepseek-flash"))


# ------------------------------------------------------------ 名字 → 身份


def test_exact_name_resolves_to_that_person() -> None:
    assert _resolve_mention("李孬蛋", CANDIDATES) == ("李孬蛋", "wxid_vjxd2y9fhbd422")


def test_leading_at_sign_and_spaces_are_tolerated() -> None:
    """模型经常把整句「@李孬蛋」原样塞进来，那不是另一个名字。"""
    assert _resolve_mention(" @李孬蛋 ", CANDIDATES) == ("李孬蛋", "wxid_vjxd2y9fhbd422")


def test_prefix_of_a_known_name_resolves() -> None:
    """「孬蛋」「洋哥」这类别名本来就该落到同一个人身上。"""
    assert _resolve_mention("孬蛋", CANDIDATES) == ("李孬蛋", "wxid_vjxd2y9fhbd422")


def test_unknown_name_never_resolves() -> None:
    """名单外的人一律不 @：模型会从对话里学名字，不知道谁在群里。"""
    assert _resolve_mention("牛哥", CANDIDATES) is None


def test_ambiguous_name_never_resolves() -> None:
    """两个人都叫「洋哥」时宁可不 @，也不能 @ 错人。"""
    candidates = (("洋哥", "wxid_a"), ("洋哥", "wxid_b"))
    assert _resolve_mention("洋哥", candidates) is None


def test_empty_name_and_empty_list_are_no_ops() -> None:
    assert _resolve_mention("", CANDIDATES) is None
    assert _resolve_mention("李孬蛋", ()) is None


# ------------------------------------------------------------ 生成与协议


async def test_model_mention_is_resolved_into_the_draft() -> None:
    llm = FakeLlm(
        json.dumps({"should_send": True, "reply": "@李孬蛋 出来一下", "mention": "李孬蛋"})
    )

    result = await generator(llm).generate(command())

    assert isinstance(result, Ok)
    draft = result.value
    assert draft.mention_channel_user_id == "wxid_vjxd2y9fhbd422"
    assert draft.mention_display_name == "李孬蛋"


async def test_unresolvable_mention_drops_the_mention_but_keeps_the_reply() -> None:
    """@ 失败不是回复失败。整条丢掉的话用户看到的是"它不回我"。"""
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "他人不在这群", "mention": "牛哥"}))

    result = await generator(llm).generate(command())

    assert isinstance(result, Ok)
    assert result.value.text == "他人不在这群"
    assert result.value.mention_channel_user_id == ""


async def test_prompt_offers_only_the_people_in_the_list() -> None:
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "在"}))

    await generator(llm).generate(command())

    prompt_text = "\n".join(message.content for message in llm.requests[0].messages)
    assert "mention" in prompt_text
    assert "李孬蛋" in prompt_text and "茶云" in prompt_text


async def test_prompt_forbids_claiming_mentions_when_the_list_is_empty() -> None:
    """没有 @ 能力时必须明说——"先答应再做不到"是真机实测过的坑。"""
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "你 @ 他一下"}))

    await generator(llm).generate(command(candidates=()))

    prompt_text = "\n".join(message.content for message in llm.requests[0].messages)
    assert "@ 不到人" in prompt_text
    assert "没有权限" in prompt_text
