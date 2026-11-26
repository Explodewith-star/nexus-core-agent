from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from nexus.modules.conversation.application.images import OBSERVATION_MAX_CHARS
from nexus.modules.conversation.application.prompt import StableBlocks
from nexus.modules.conversation.application.reply import (
    GenerateReplyCommand,
    ReplyGenerationConfig,
    ReplyGenerator,
    _dedupe_families,
    output_token_budget,
)
from nexus.modules.conversation.domain.participation import (
    ParticipationDecision,
    ParticipationReason,
)
from nexus.modules.conversation.domain.sticker_policy import StickerRule, StickerUse, admits
from nexus.modules.conversation.domain.sticker_shelf import StickerHit, StickerLabel
from nexus.modules.conversation.domain.value_objects import IncomingMessage
from nexus.shared.application.clock import Clock
from nexus.shared.application.llm import (
    LlmCallError,
    LlmImage,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    LlmUsage,
)
from nexus.shared.application.result import Err, Ok
from nexus.shared.domain.errors import InvalidValueError, LlmUnavailableError

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)

STABLE = StableBlocks(rules="你是群聊助手。", persona="人格：大肥鱼。", tool_contract="工具：none")

USAGE = LlmUsage(input_tokens=900, cached_tokens=800, output_tokens=30)


class FakeClock:
    def now(self) -> datetime:
        return NOW


class FakeLlm:
    def __init__(self, outcome: str | Exception, *, finish_reason: str = "stop") -> None:
        self._outcome = outcome
        self._finish_reason = finish_reason
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return LlmResponse(
            text=self._outcome,
            model=request.model,
            usage=USAGE,
            finish_reason=self._finish_reason,
            latency_ms=42,
        )


def command(
    *,
    memory: str = "",
    max_chars: int = 200,
    reason: ParticipationReason | None = None,
    batch_size: int = 1,
    images: tuple[LlmImage, ...] = (),
    text: str | None = None,
    quoted: str = "",
    mind: str = "",
) -> GenerateReplyCommand:
    return GenerateReplyCommand(
        conversation_id="c1",
        message=IncomingMessage(
            message_id="m1",
            sender_channel_user_id="u1",
            occurred_at=NOW,
            channel_sequence=1,
        ),
        images=images,
        decision=ParticipationDecision(
            should_reply=True,
            reason=reason or ParticipationReason.DIRECT_MENTION,
            message_id="m1",
            estimated_cost=5,
            confidence=1.0,
        ),
        stable=STABLE,
        memory=memory,
        recent_messages="小明：在吗",
        message_text=(text if text is not None else ("第一条\n第二条" if batch_size > 1 else None)),
        batch_size=batch_size,
        quoted=quoted,
        mind=mind,
    )


def generator(llm: LlmProvider, *, max_chars: int = 200) -> ReplyGenerator:
    return ReplyGenerator(
        llm, FakeClock(), ReplyGenerationConfig(max_chars=max_chars, model="deepseek-flash")
    )


async def test_image_observation_is_parsed_and_capped() -> None:
    """``image_gist`` 是顺手给的备注：解析它、截到上限，但绝不因它判失败。"""
    gist = "一只橘猫趴在键盘上" * 6
    llm = FakeLlm(
        json.dumps(
            {
                "should_send": True,
                "reply": "这猫好胖。",
                "reason": "direct",
                "image_gist": gist,
            }
        )
    )

    result = await generator(llm).generate(command(images=(_image(),)))

    assert isinstance(result, Ok)
    assert 0 < len(result.value.image_gist) <= OBSERVATION_MAX_CHARS


async def test_image_gist_is_only_requested_when_this_turn_has_pictures() -> None:
    """无图轮多问一个字段只会让 Prompt 变长、模型更容易跑偏。"""
    with_image = FakeLlm(json.dumps({"should_send": True, "reply": "好", "reason": "direct"}))
    without_image = FakeLlm(json.dumps({"should_send": True, "reply": "好", "reason": "direct"}))

    await generator(with_image).generate(command(images=(_image(),)))
    await generator(without_image).generate(command())

    assert "image_gist" in with_image.requests[0].messages[-1].content
    assert "image_gist" not in without_image.requests[0].messages[-1].content


def _image() -> LlmImage:
    return LlmImage(
        source_message_id="m1",
        media_ref="image:test",
        mime_type="image/png",
        data=b"synthetic",
    )


async def test_plain_reply_is_returned() -> None:
    llm = FakeLlm(
        json.dumps({"should_send": True, "reply": "在的，磁盘满了。", "reason": "direct"})
    )

    result = await generator(llm).generate(command())

    assert isinstance(result, Ok)
    draft = result.value
    assert draft.text == "在的，磁盘满了。"
    assert draft.suppressed is False
    assert draft.truncated is False
    assert draft.usage.cached_tokens == 800
    assert draft.latency_ms == 42


async def test_model_can_decline_to_reply() -> None:
    llm = FakeLlm(json.dumps({"should_send": False, "reply": "", "reason": "small_talk"}))

    result = await generator(llm).generate(command())

    assert isinstance(result, Ok)
    assert result.value.suppressed is True
    assert result.value.text == ""
    assert result.value.reason == "small_talk"


async def test_parts_are_kept_for_multi_bubble_sending() -> None:
    """W3 分条：模型给 parts 就按段发，text 仍是全文供核验使用。"""
    llm = FakeLlm(
        json.dumps({"should_send": True, "parts": ["先扩容。", "再看慢日志。"], "reason": "x"})
    )

    result = await generator(llm).generate(command())

    assert isinstance(result, Ok)
    assert result.value.parts == ("先扩容。", "再看慢日志。")
    assert result.value.text == "先扩容。\n再看慢日志。"


async def test_parts_are_capped_at_three() -> None:
    """段数是硬上限：分条等于同会话连发，与封号风险直接冲突。"""
    llm = FakeLlm(
        json.dumps({"should_send": True, "parts": ["一", "二", "三", "四", "五"], "reason": "x"})
    )

    result = await generator(llm).generate(command())

    assert isinstance(result, Ok)
    assert result.value.parts == ("一", "二", "三")


async def test_truncation_collapses_parts_into_one() -> None:
    """被截断时并成一条发：否则会出现"第一段完整、第二段被剪过"的前后不一致。"""
    llm = FakeLlm(
        json.dumps(
            {"should_send": True, "parts": ["第一句很长很长。", "第二句更长更长。"], "reason": "x"}
        )
    )

    result = await generator(llm, max_chars=10).generate(command())

    assert isinstance(result, Ok)
    assert result.value.truncated is True
    assert result.value.parts == ()


async def test_single_reply_has_no_parts() -> None:
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "好"}))

    result = await generator(llm).generate(command())

    assert isinstance(result, Ok)
    assert result.value.parts == ()


async def test_string_false_is_accepted() -> None:
    llm = FakeLlm('{"should_send": "false", "reply": "嗯", "reason": "x"}')

    result = await generator(llm).generate(command())

    assert isinstance(result, Ok)
    assert result.value.suppressed is True


async def test_empty_reply_is_treated_as_suppressed() -> None:
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "   "}))

    result = await generator(llm).generate(command())

    assert isinstance(result, Ok)
    assert result.value.suppressed is True
    assert result.value.reason == "empty_reply"


async def test_malformed_json_is_rejected() -> None:
    llm = FakeLlm("这不是 JSON")

    result = await generator(llm).generate(command())

    assert isinstance(result, Err)
    assert isinstance(result.error, InvalidValueError)


async def test_non_object_json_is_rejected() -> None:
    llm = FakeLlm("[1, 2, 3]")

    result = await generator(llm).generate(command())

    assert isinstance(result, Err)
    assert isinstance(result.error, InvalidValueError)


async def test_long_reply_is_truncated_at_sentence_boundary() -> None:
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "第一句话。第二句话很长很长。"}))

    result = await generator(llm, max_chars=10).generate(command())

    assert isinstance(result, Ok)
    assert result.value.truncated is True
    assert result.value.text == "第一句话。"
    assert len(result.value.text) <= 10


async def test_long_reply_without_punctuation_is_hard_truncated() -> None:
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "啊啊啊啊啊啊啊啊啊啊"}))

    result = await generator(llm, max_chars=5).generate(command())

    assert isinstance(result, Ok)
    assert result.value.truncated is True
    assert result.value.text.endswith("…")
    assert len(result.value.text) == 5


async def test_llm_failure_returns_unavailable_error() -> None:
    llm = FakeLlm(LlmCallError("boom", retryable=True))

    result = await generator(llm).generate(command())

    assert isinstance(result, Err)
    assert isinstance(result.error, LlmUnavailableError)
    assert result.error.http_status == 503
    assert result.error.code == "llm_unavailable"


async def test_request_uses_json_mode_and_config() -> None:
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "好"}))

    await generator(llm).generate(command())

    request = llm.requests[0]
    assert request.json_mode is True
    assert request.model == "deepseek-flash"
    assert request.temperature == 0.8
    # token 预算按字数上限推算，不能低于 config 的值：
    # 字数上限与 token 上限脱节会让模型写到一半被砍、JSON 半截、解析失败。
    assert request.max_output_tokens == output_token_budget(200, 400)


async def test_token_budget_scales_with_max_chars() -> None:
    """字数上限调大时 token 预算必须跟着涨。

    实测：max_chars 改成 400、token 预算仍是 400，模型写到一半被砍，
    JSON 半截 → 解析失败 → 每条消息白烧好几次调用。
    """
    assert output_token_budget(400, 400) > 400
    assert output_token_budget(800, 400) > output_token_budget(400, 400)
    # 预算已经够大时不被压低
    assert output_token_budget(10, 4000) == 4000


async def test_token_budget_allows_for_overshoot() -> None:
    """预算必须给"模型超出字数上限"留余量，否则 JSON 会被砍成半截。

    评估集实测：上限 150 时近两成回复写到 200~400 字，按上限算的预算
    撑不住，JSON 半截 → ``invalid_value`` → 整条消息被放弃。
    用户看到的是"它不回我"，而原因跟问题毫无关系。

    多给的预算不花钱（按实际输出计费），换来 JSON 一定完整收尾；
    真正的裁字由 ``_truncate`` 在句子边界做。
    """
    # 150 字上限至少要有容纳 300 字的预算
    assert output_token_budget(150, 400) >= int(300 * 1.6)


async def test_truncated_output_drops_dangling_list_marker() -> None:
    """被 token 上限砍断时，末尾只剩 "5." 的残行必须剪掉。

    实测真实回复以 "\\n5." 结尾——发到微信里看起来就是"消息没写完"。
    """
    llm = FakeLlm(
        json.dumps({"should_send": True, "reply": "三种原因：\n1. 碎片\n2. 大 key\n3. 从库\n5."}),
        finish_reason="length",
    )

    result = await generator(llm).generate(command())

    assert isinstance(result, Ok)
    assert not result.value.text.rstrip().endswith("5.")
    assert "3. 从库" in result.value.text


async def test_truncation_drops_dangling_list_marker() -> None:
    """按句号截断后仍可能以「\\n5.」收尾，必须剪掉。

    评估集实测：``短期先扩内存顶住。\\n5.`` —— 发到微信里就是"消息没写完"。
    """
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "先扩内存顶住。\n然后看慢日志。\n5."}))

    result = await generator(llm, max_chars=10).generate(command())

    assert isinstance(result, Ok)
    assert result.value.truncated is True
    assert not result.value.text.rstrip().endswith("5.")
    assert result.value.text == "先扩内存顶住。"


async def test_normal_stop_keeps_trailing_content_untouched() -> None:
    """模型正常结束时即便末行像序号也不许动——那是它自己认为完整的输出。"""
    llm = FakeLlm(
        json.dumps({"should_send": True, "reply": "有两个原因：\n1. 碎片\n2."}),
        finish_reason="stop",
    )

    result = await generator(llm).generate(command())

    assert isinstance(result, Ok)
    assert result.value.text.rstrip().endswith("2.")


async def test_system_prefix_is_stable_across_different_memory() -> None:
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "好"}))
    gen = generator(llm)

    await gen.generate(command(memory="用户喜欢喝茶"))
    await gen.generate(command(memory="用户喜欢猫"))

    first, second = llm.requests[0].messages, llm.requests[1].messages
    assert first[0].content == second[0].content
    assert first[1].content != second[1].content


async def test_instruction_carries_budget_and_reason() -> None:
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "好"}))

    await generator(llm, max_chars=50).generate(command())

    user_content = llm.requests[0].messages[1].content
    assert "50 字" in user_content
    assert "direct_mention" in user_content
    assert "should_send" in user_content
    assert "超过两句话就必须分条" in user_content


async def test_quoted_content_reaches_the_prompt_as_old_words() -> None:
    """被引用的那段话必须进 Prompt，且必须标明“是旧话”。

    2026-11-17 真机：对方引用一段诗 + 「你给我记住吗」，她只看到后半句，
    回了一句“什么诗？”——引用内容对她完全不存在。
    """
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "好"}))

    await generator(llm).generate(command(text="你给我记住吗", quoted="- 床前明月光，疑是地上霜"))

    user_content = llm.requests[0].messages[1].content
    assert "床前明月光" in user_content
    assert "被引用的旧话" in user_content
    assert "你给我记住吗" in user_content


async def test_no_quote_block_when_nothing_is_quoted() -> None:
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "好"}))

    await generator(llm).generate(command(text="在吗"))

    assert "被引用的旧话" not in llm.requests[0].messages[1].content


async def test_feeling_instruction_requires_a_sincere_apology_to_deescalate() -> None:
    llm = FakeLlm(
        json.dumps(
            {
                "should_send": True,
                "thought": "知道他不是故意的",
                "feeling": "warmed",
                "noticed": "",
                "reply": "好吧，先不跟你计较了",
                "reason": "x",
            }
        )
    )

    await generator(llm).generate(command())

    user_content = llm.requests[0].messages[1].content
    assert "必须评价当前这条消息" in user_content
    assert "明确道歉并停止攻击时，必须选 warmed 或 neutral" in user_content


async def test_direct_chat_prefers_one_short_message_without_forced_parts() -> None:
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "好"}))

    await generator(llm).generate(command(reason=ParticipationReason.DIRECT_MESSAGE))

    user_content = llm.requests[0].messages[1].content
    assert "私聊日常优先用 reply 发一条一两句、目标不超过 60 字的短消息" in user_content
    assert "技术问题先给最关键的一两步和风险" in user_content
    assert "超过两句话或有多个互不相关的问题时，必须用 parts" in user_content
    assert "不要把长回复塞进一个大段" in user_content


async def test_batch_instruction_requires_coverage_of_every_question() -> None:
    """W5：合并成一轮不能变成"只答最后一句"。"""
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "分别看磁盘和日志。"}))

    await generator(llm).generate(command(batch_size=3))

    user_content = llm.requests[0].messages[1].content
    assert "把这 3 条当成一次请求，只回一条" in user_content
    assert "逐项作答" in user_content
    assert "每个独立问题和明确要求" in user_content
    assert "不能只答最后一条或漏掉前文" in user_content


async def test_directed_message_must_be_answered() -> None:
    """被点名时不能给模型"可以不回"的许可。

    真机实测：群里「@我真的不是肥鱼 你在吗」判成 ``model_suppressed``，
    理由"只是点名确认在不在，不需要回复"——用户看到的就是它不理人。
    """
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "在。"}))

    await generator(llm).generate(command(reason=ParticipationReason.DIRECT_MENTION))

    user_content = llm.requests[0].messages[1].content
    assert "必须给出回复" in user_content
    assert "不值得回复" not in user_content
    assert "不知道答案也必须如实说明不知道或请求澄清" in user_content
    assert "只有内容确实无从回应时才设 false" not in user_content


async def test_undirected_message_allows_declining() -> None:
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "在。"}))

    await generator(llm).generate(command(reason=ParticipationReason.INTEREST_MATCH))

    user_content = llm.requests[0].messages[1].content
    assert "不值得接" in user_content
    assert "必须给出回复" not in user_content


# ------------------------------------------------------------------ 表情

STICKER_MD5 = "66047f74cb583db50429ab876947eeaf"


def sticker_generator(llm: LlmProvider) -> ReplyGenerator:
    return ReplyGenerator(
        llm,
        FakeClock(),
        ReplyGenerationConfig(
            model="deepseek-flash",
            sticker_catalog=((STICKER_MD5, "鲸鱼娘举问号"), ("1" * 32, "看戏")),
        ),
    )


async def test_sticker_is_only_requested_when_a_catalog_exists() -> None:
    """没有目录就不问这个问题：多问一个字段只会让 Prompt 变长、模型更容易跑偏。"""
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "好"}))

    await generator(llm).generate(command())

    prompt = llm.requests[0].messages[-1].content
    assert "sticker" not in prompt


async def test_sticker_catalog_is_offered_and_pick_is_resolved_to_md5() -> None:
    llm = FakeLlm(
        json.dumps(
            {"should_send": True, "reply": "行吧。", "sticker": STICKER_MD5[:8], "reason": "direct"}
        )
    )

    result = await sticker_generator(llm).generate(command())

    prompt = llm.requests[0].messages[-1].content
    assert STICKER_MD5[:8] in prompt
    assert "鲸鱼娘举问号" in prompt
    assert isinstance(result, Ok)
    assert result.value.sticker == STICKER_MD5


async def test_sticker_outside_the_catalog_is_dropped_not_fatal() -> None:
    """模型编一个不存在的编号：只是这次不发表情，回复照发。"""
    llm = FakeLlm(
        json.dumps({"should_send": True, "reply": "行吧。", "sticker": "deadbeef", "reason": "x"})
    )

    result = await sticker_generator(llm).generate(command())

    assert isinstance(result, Ok)
    assert result.value.sticker == ""
    assert result.value.text == "行吧。"


async def test_suppressed_reply_never_carries_a_sticker() -> None:
    llm = FakeLlm(
        json.dumps(
            {"should_send": False, "reply": "", "sticker": STICKER_MD5[:8], "reason": "small_talk"}
        )
    )

    result = await sticker_generator(llm).generate(command())

    assert isinstance(result, Ok)
    assert result.value.sticker == ""


# ------------------------------------------------------------------ 表情频次闸
#
# 2026-11-11 实测：55 条回复配了 22 张表情（40%），其中 14 张是同一张。
# 提示词里写「十条里挑一条」完全无效，只能在代码里计数。


def _sticker_reply(md5: str) -> str:
    return json.dumps(
        {"should_send": True, "reply": "行吧。", "sticker": md5[:8], "reason": "direct"}
    )


def gated_generator(
    llm: LlmProvider,
    clock: Clock | None = None,
    *,
    gap: int = 0,
    per_hour: int = 2,
    min_gap_minutes: int = 5,
) -> ReplyGenerator:
    return ReplyGenerator(
        llm,
        clock or FakeClock(),
        ReplyGenerationConfig(
            model="deepseek-flash",
            sticker_catalog=((STICKER_MD5, "鲸鱼娘举问号"), ("1" * 32, "看戏")),
            sticker_min_reply_gap=gap,
            sticker_same_per_hour=per_hour,
            sticker_same_min_gap_minutes=min_gap_minutes,
        ),
    )


class MutableClock:
    """能往前走的时间。同一张表情的口径是"1 小时几次 / 间隔几分钟"，
    用固定时钟测不出来。"""

    def __init__(self, start: datetime = NOW) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, **kwargs: int) -> None:
        self._now = self._now + timedelta(**kwargs)


async def test_same_sticker_is_blocked_inside_the_min_gap() -> None:
    """同一张隔 2 分钟又来：拦掉（口径是 5 分钟）。"""
    llm = FakeLlm(_sticker_reply(STICKER_MD5))
    clock = MutableClock()
    generator_instance = gated_generator(llm, clock)

    first = await generator_instance.generate(command())
    clock.advance(minutes=2)
    too_soon = await generator_instance.generate(command())

    assert isinstance(first, Ok) and first.value.sticker == STICKER_MD5
    assert isinstance(too_soon, Ok) and too_soon.value.sticker == ""


async def test_same_sticker_opens_again_after_the_min_gap() -> None:
    """隔够 5 分钟就允许——闸是"别连着刷同一张"，不是"以后别用"。"""
    llm = FakeLlm(_sticker_reply(STICKER_MD5))
    clock = MutableClock()
    generator_instance = gated_generator(llm, clock)

    first = await generator_instance.generate(command())
    clock.advance(minutes=6)
    second = await generator_instance.generate(command())

    assert isinstance(first, Ok) and first.value.sticker == STICKER_MD5
    assert isinstance(second, Ok) and second.value.sticker == STICKER_MD5


async def test_same_sticker_is_blocked_after_two_in_an_hour() -> None:
    """1 小时内第 3 次：拦掉（口径是 1 小时最多 2 次）。"""
    llm = FakeLlm(_sticker_reply(STICKER_MD5))
    clock = MutableClock()
    generator_instance = gated_generator(llm, clock)

    await generator_instance.generate(command())
    clock.advance(minutes=6)
    await generator_instance.generate(command())
    clock.advance(minutes=6)
    third = await generator_instance.generate(command())

    assert isinstance(third, Ok) and third.value.sticker == ""


def test_another_sticker_is_not_blocked_by_the_same_one() -> None:
    """口径是**按同一张**：换成另一张不受影响，否则等于限制她的情绪表达。"""
    rule = StickerRule(same_per_hour=2, same_min_gap=timedelta(minutes=5))
    uses = (
        StickerUse(md5=STICKER_MD5, at=NOW),
        StickerUse(md5=STICKER_MD5, at=NOW + timedelta(minutes=6)),
    )

    blocked = admits(uses, md5=STICKER_MD5, now=NOW + timedelta(minutes=7), rule=rule)
    other = admits(uses, md5="1" * 32, now=NOW + timedelta(minutes=7), rule=rule)

    assert blocked is False
    assert other is True


async def test_order_replaces_a_sticker_that_is_still_cooling() -> None:
    """**点单轮次必须发出去，但不能还是那一张**。

    真实事故（2026-11-20）：用户说「换一张 这张你发的太多了」，2 分钟后又收到
    同一张。根因是点单分支整体跳过了同张闸——用户要的是"别的"，系统却因为
    "被点单"放行了同一张。现在点单轮次从冷却之外的挑一张最久没用过的。
    """
    llm = FakeLlm(_sticker_reply(STICKER_MD5))
    clock = MutableClock()
    generator_instance = gated_generator(llm, clock)

    first = await generator_instance.generate(command())
    clock.advance(seconds=30)
    ordered = await generator_instance.generate(command(text="发张别的表情包吧"))

    assert isinstance(first, Ok) and first.value.sticker == STICKER_MD5
    assert isinstance(ordered, Ok)
    assert ordered.value.sticker == "1" * 32


async def test_complaint_never_repeats_even_after_the_min_gap() -> None:
    """隔了 6 分钟（闸本身已放行）也不能再发同一张：对方刚说"这张你发的太多了"。"""
    llm = FakeLlm(_sticker_reply(STICKER_MD5))
    clock = MutableClock()
    generator_instance = gated_generator(llm, clock)

    await generator_instance.generate(command())
    clock.advance(minutes=6)
    complained = await generator_instance.generate(command(text="换一张 这张你发的太多了"))

    assert isinstance(complained, Ok)
    assert complained.value.sticker == "1" * 32


async def test_prompt_hides_the_sticker_that_is_still_cooling() -> None:
    """不可用的编号不能出现在候选里。

    让模型挑一个注定被丢掉的值，它只会替这次拦截编个理由
    （实测："我这就这点库存"「发了发了」）。
    """
    llm = FakeLlm(_sticker_reply(STICKER_MD5))
    generator_instance = gated_generator(llm)

    await generator_instance.generate(command())
    await generator_instance.generate(command())

    prompt = llm.requests[1].messages[-1].content
    assert STICKER_MD5[:8] not in prompt
    assert ("1" * 32)[:8] in prompt


async def test_everything_cooling_turns_the_sticker_slot_off() -> None:
    """目录全在冷却时干脆不问它挑：提示词说"必须填空"，闸门也真的返回空。"""
    llm = FakeLlm(_sticker_reply(STICKER_MD5))
    clock = MutableClock()
    generator_instance = gated_generator(llm, clock)

    await generator_instance.generate(command())
    await generator_instance.generate(command(text="再发一张吧"))
    silent = await generator_instance.generate(command())

    prompt = llm.requests[2].messages[-1].content
    assert "sticker 必须填空字符串" in prompt
    assert isinstance(silent, Ok) and silent.value.sticker == ""


async def test_requested_prompt_demands_a_sticker_and_forbids_inventory_talk() -> None:
    """点单轮次的提示词：必须配、只从可用的里挑、不许评价自己的表情库存。"""
    llm = FakeLlm(_sticker_reply(STICKER_MD5))
    generator_instance = gated_generator(llm)

    await generator_instance.generate(command(text="来一张表情包"))

    prompt = llm.requests[0].messages[-1].content
    assert "必须配" in prompt
    assert "不要评价自己的表情" in prompt
    assert "库存" in prompt


async def test_sticker_prompt_tells_her_which_ones_she_just_used() -> None:
    """光给 id 等于没告知：提示词里要用**描述**点名"这几张刚用过"。"""
    llm = FakeLlm(_sticker_reply(STICKER_MD5))
    generator_instance = gated_generator(llm)

    await generator_instance.generate(command())
    await generator_instance.generate(command())

    prompt = llm.requests[1].messages[-1].content
    assert "最近配过" in prompt
    assert "鲸鱼娘举问号" in prompt
    assert "每三四条回复最多配一次" in prompt


# ------------------------------------------------------------------ 引用回复


def quote_generator(llm: LlmProvider, *, gap: int = 4) -> ReplyGenerator:
    return ReplyGenerator(
        llm,
        FakeClock(),
        ReplyGenerationConfig(model="deepseek-flash", quote_min_reply_gap=gap),
    )


def _quote_reply() -> str:
    return json.dumps(
        {"should_send": True, "reply": "那句我说错了。", "quote": True, "reason": "direct"}
    )


async def test_quote_flag_is_parsed_from_the_model_output() -> None:
    result = await quote_generator(FakeLlm(_quote_reply())).generate(command())

    assert isinstance(result, Ok)
    assert result.value.quote is True


async def test_quote_is_rate_limited_within_a_conversation() -> None:
    """模型连着每条都想引用：按 gap 闸成"四条最多一次"。"""
    generator_instance = quote_generator(FakeLlm(_quote_reply()), gap=2)

    results = [await generator_instance.generate(command()) for _ in range(4)]
    flags = [item.value.quote for item in results if isinstance(item, Ok)]

    assert flags == [True, False, False, True]


async def test_quote_instruction_is_only_offered_for_group_turns() -> None:
    """私聊引用像在抬杠：一对一那一支根本不给这个字段。"""
    group_llm = FakeLlm(_quote_reply())
    direct_llm = FakeLlm(
        json.dumps({"should_send": True, "reply": "好。", "reason": "direct_message"})
    )

    await quote_generator(group_llm).generate(command())
    await quote_generator(direct_llm).generate(command(reason=ParticipationReason.DIRECT_MESSAGE))

    assert '"quote"' in group_llm.requests[0].messages[-1].content
    assert '"quote"' not in direct_llm.requests[0].messages[-1].content


class _FakeStickerUsage:
    """只有跨会话记录（全局闸用），会话内记录走进程内缓存。"""

    def __init__(self, global_uses: tuple[StickerUse, ...]) -> None:
        self._global = global_uses

    async def recent_sticker_uses(
        self, *, conversation_id: str, since: datetime
    ) -> tuple[StickerUse, ...]:
        del conversation_id, since
        return ()

    async def recent_global_sticker_uses(self, *, since: datetime) -> tuple[StickerUse, ...]:
        return tuple(item for item in self._global if item.at >= since)


def _sticker_only_reply(md5: str) -> str:
    return json.dumps({"should_send": True, "reply": "", "sticker": md5[:8], "reason": "direct"})


async def test_sticker_only_reply_needs_no_text() -> None:
    """只发表情不说话：真人最高频的动作之一，空正文不该把它判成空回复。"""
    result = await gated_generator(FakeLlm(_sticker_only_reply(STICKER_MD5))).generate(command())

    assert isinstance(result, Ok)
    assert result.value.suppressed is False
    assert result.value.text == ""
    assert result.value.parts == ()
    assert result.value.sticker == STICKER_MD5


async def test_sticker_only_is_suppressed_when_the_pick_is_unusable() -> None:
    """挑了个不在目录里的编号 + 没有正文：这一轮确实没话可说，走 no_reply。"""
    result = await gated_generator(FakeLlm(_sticker_only_reply("deadbeef"))).generate(command())

    assert isinstance(result, Ok)
    assert result.value.suppressed is True
    assert result.value.reason == "sticker_only_blocked"


async def test_long_text_drops_the_sticker_not_the_reply() -> None:
    """配表情的正文要短；真写长了只丢表情，正文照发（丢回复才是事故）。"""
    long_reply = json.dumps(
        {
            "should_send": True,
            "reply": "行行行我举手投降，你说的都对，我这就把话收回去还不行吗。",
            "sticker": STICKER_MD5[:8],
            "reason": "direct",
        }
    )

    result = await gated_generator(FakeLlm(long_reply)).generate(command())

    assert isinstance(result, Ok)
    assert result.value.sticker == ""
    assert result.value.text.startswith("行行行我举手")


async def test_same_sticker_is_capped_across_conversations() -> None:
    """单会话闸看不出"她今天在四个群里各发了一遍同一张"。"""
    usage = _FakeStickerUsage(
        tuple(StickerUse(md5=STICKER_MD5, at=NOW - timedelta(minutes=30 * i)) for i in range(4))
    )
    generator_instance = ReplyGenerator(
        FakeLlm(_sticker_reply(STICKER_MD5)),
        FakeClock(),
        ReplyGenerationConfig(
            model="deepseek-flash",
            sticker_catalog=((STICKER_MD5, "鲸鱼娘举问号"), ("1" * 32, "看戏")),
            sticker_same_per_day=4,
        ),
        sticker_usage=usage,
    )

    result = await generator_instance.generate(command())

    assert isinstance(result, Ok)
    assert result.value.sticker == ""


async def test_prompt_withholds_the_sticker_choice_when_the_gap_is_not_reached() -> None:
    """提示词必须说真话：代码要求隔 3 条，就不能只写「上一条配过就别配」。"""
    llm = FakeLlm(_sticker_reply(STICKER_MD5))
    generator_instance = gated_generator(llm, gap=3)

    await generator_instance.generate(command())
    await generator_instance.generate(command())

    prompt = llm.requests[1].messages[-1].content
    assert "sticker 必须填空字符串" in prompt


class _FakeRetriever:
    """给生成器用的检索替身：只返回固定候选，记录收到的查询。"""

    def __init__(self, hits: tuple[StickerHit, ...]) -> None:
        self._hits = hits
        self.queries: list[str] = []
        self.instances: list[str] = []

    @property
    def enabled(self) -> bool:
        return True

    async def index(self, *, tenant_id: str, items: object) -> int:
        del tenant_id, items
        return 0

    async def search(self, **kwargs: object) -> tuple[StickerHit, ...]:
        self.queries.append(str(kwargs.get("query")))
        self.instances.append(str(kwargs.get("channel_instance_id")))
        return self._hits


def _hit(md5: str, scene: str, substitutes: tuple[str, ...]) -> StickerHit:
    return StickerHit(
        md5=md5,
        labels=StickerLabel(substitutes=substitutes, scene=scene),
        similarity=0.9,
    )


async def test_retrieval_candidates_replace_the_full_catalog_in_the_prompt() -> None:
    """有候选就只给这几张：目录涨到几百张时 Prompt 不能跟着涨。"""
    hits = (
        _hit("a" * 32, "被指责但不想认真回应时", ("你骂我也没用", "反正我摆烂", "我就这样了")),
        _hit("b" * 32, "真的很委屈想哭的时候", ("我不说了", "你开心就好", "算了")),
    )
    retriever = _FakeRetriever(hits)
    llm = FakeLlm(_sticker_reply(STICKER_MD5))
    generator_instance = ReplyGenerator(
        llm,
        FakeClock(),
        ReplyGenerationConfig(
            model="deepseek-flash",
            sticker_catalog=(
                (STICKER_MD5, "鲸鱼娘举问号"),
                ("a" * 32, "嘴硬"),
                ("b" * 32, "委屈"),
            ),
            sticker_retrieval_topk=8,
            channel_instance_id="wx-test",
        ),
        sticker_retriever=retriever,
    )

    result = await generator_instance.generate(command(text="你是不是傻"))

    prompt = llm.requests[0].messages[-1].content
    assert "能替代：你骂我也没用" in prompt
    assert "场景：被指责但不想认真回应时" in prompt
    assert "sticker_intent" in prompt
    assert retriever.queries, "检索必须被调用"
    assert retriever.instances == ["wx-test"]
    assert isinstance(result, Ok)
    assert result.value.sticker == ""


async def test_complaint_with_no_eligible_sticker_keeps_the_global_limit() -> None:
    usage = _FakeStickerUsage((StickerUse(md5=STICKER_MD5, at=NOW),) * 4)
    llm = FakeLlm(json.dumps({"should_send": True, "reply": "", "sticker": STICKER_MD5}))
    generator_instance = ReplyGenerator(
        llm,
        FakeClock(),
        ReplyGenerationConfig(sticker_catalog=((STICKER_MD5, "鲸鱼娘举问号"),)),
        sticker_usage=usage,
    )

    result = await generator_instance.generate(command(text="换一张，这张你发太多了"))

    assert isinstance(result, Ok)
    assert result.value.sticker == ""
    assert result.value.text
    assert not result.value.suppressed


async def test_retrieval_query_carries_her_own_state() -> None:
    """只用对方的话检索会检索到"镜像情绪"（被骂→委屈）；拼上她的状态才会是她的反应。"""
    retriever = _FakeRetriever(())
    generator_instance = ReplyGenerator(
        FakeLlm(_sticker_reply(STICKER_MD5)),
        FakeClock(),
        ReplyGenerationConfig(
            model="deepseek-flash",
            sticker_catalog=((STICKER_MD5, "鲸鱼娘举问号"),),
            sticker_retrieval_topk=8,
        ),
        sticker_retriever=retriever,
    )

    await generator_instance.generate(command(text="你是不是傻", mind="此刻有点烦"))

    assert "你是不是傻" in retriever.queries[0]
    assert "此刻有点烦" in retriever.queries[0]


async def test_empty_retrieval_falls_back_to_the_catalog_list() -> None:
    """向量库还没索引过时不能变成"没有候选也没有清单"。"""
    llm = FakeLlm(_sticker_reply(STICKER_MD5))
    generator_instance = ReplyGenerator(
        llm,
        FakeClock(),
        ReplyGenerationConfig(
            model="deepseek-flash",
            sticker_catalog=((STICKER_MD5, "鲸鱼娘举问号"),),
            sticker_retrieval_topk=8,
        ),
        sticker_retriever=_FakeRetriever(()),
    )

    await generator_instance.generate(command())

    prompt = llm.requests[0].messages[-1].content
    assert "鲸鱼娘举问号" in prompt
    assert "sticker_intent" not in prompt


def test_dedupe_keeps_at_most_two_from_one_scene_family() -> None:
    """一次给 5 张"被怼了还在嘴硬"，等于只有一个选项。"""
    hits = [
        _hit("a" * 32, "被指责但不想认真回应时", ("甲", "乙", "丙")),
        _hit("b" * 32, "被指责但完全不打算回", ("甲", "乙", "丙")),
        _hit("c" * 32, "被指责但懒得理你", ("甲", "乙", "丙")),
        _hit("d" * 32, "真的很委屈想哭的时候", ("甲", "乙", "丙")),
    ]

    kept = _dedupe_families(hits, limit=8)

    assert [hit.md5[0] for hit in kept] == ["a", "b", "d"]


async def test_sticker_fallback_list_carries_the_on_image_text() -> None:
    """降级清单也必须带"图上的字"。

    2026-11-25 实测：检索报错退回清单时只剩"第一句替代语"，于是她给
    「这围裙是按我做的？」配了一张图上写着「压力一只蓝色大肥鱼？」的表情，
    对方读成"你在压我"。清单里少一个字段，观感就从"俏皮"变成"莫名其妙"。
    """
    label = StickerLabel(
        substitutes=("啊？我吗", "别压力我", "我只是一条鱼"),
        scene="被突然甩锅或分配任务时",
        on_image_text="压力一只蓝色大肥鱼？",
    )
    llm = FakeLlm(_sticker_reply(STICKER_MD5))
    generator_instance = ReplyGenerator(
        llm,
        FakeClock(),
        ReplyGenerationConfig(model="deepseek-flash", sticker_catalog=((STICKER_MD5, "啊？我吗"),)),
        labels_provider=lambda: {STICKER_MD5: label},
    )

    await generator_instance.generate(command())

    prompt = llm.requests[0].messages[-1].content
    assert "图上字：压力一只蓝色大肥鱼？" in prompt
    assert "能替代：啊？我吗" in prompt
    assert "表情上的字对方也会读" in prompt
