from __future__ import annotations

from nexus.modules.conversation.application.nudge import NUDGE_DECLINES, NUDGE_REPLIES
from nexus.modules.conversation.application.nudge_expression import (
    NudgeExpressionGenerator,
    NudgeMessage,
)
from nexus.shared.application.llm import (
    LlmCallError,
    LlmRequest,
    LlmResponse,
    LlmUsage,
)


class FakeLlm:
    def __init__(self, outcome: LlmResponse | Exception) -> None:
        self.outcome = outcome
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class QueueLlm:
    """按顺序返回多个结果：用来验证「第一次不合格、第二次合格」。"""

    def __init__(self, *outcomes: LlmResponse | Exception) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _reply(text: str) -> LlmResponse:
    return LlmResponse(text=text, model="deepseek-flash", usage=LlmUsage())


async def test_group_nudge_prioritizes_another_speakers_direct_question() -> None:
    llm = FakeLlm(_reply('{"action":"reply","sources":[2],"text":"又请你啦？这次喝的啥？"}'))
    messages = (
        NudgeMessage(message_id="old", speaker="群友", text="那只羊冲过来了", candidate=True),
        NudgeMessage(
            message_id="coffee",
            speaker="甲",
            text="客户又请我喝了星巴克",
            directed=True,
            candidate=True,
        ),
        NudgeMessage(message_id="sticker", speaker="乙（拍你的人）", text="[表情]"),
    )
    result = await NudgeExpressionGenerator(llm, model="test").join_group(
        messages=messages, persona=""
    )
    assert result.source_ids == ("coffee",)
    assert result.action == "reply"
    assert llm.requests[0].json_mode


async def test_group_nudge_focuses_one_new_topic_after_a_previous_reply() -> None:
    llm = FakeLlm(_reply('{"action":"ack","sources":[],"text":"我在。"}'))
    messages = (
        NudgeMessage(message_id="old", speaker="甲", text="那只羊冲来了", candidate=True),
        NudgeMessage(message_id="previous", speaker="我", text="刚才聊完了。", agent=True),
        NudgeMessage(message_id="latte", speaker="乙", text="我们准备喝燕麦拿铁", candidate=True),
        NudgeMessage(message_id="pat", speaker="拍你的人", text="[此时拍了拍你]"),
    )
    result = await NudgeExpressionGenerator(llm, model="test").join_group(
        messages=messages, persona=""
    )
    prompt = llm.requests[0].messages[1].content
    assert "那只羊" not in prompt and "燕麦拿铁" in prompt
    assert result.action == "clarify" and result.source_ids == ("latte",)
    assert "燕麦拿铁" in result.text


async def test_group_nudge_retries_when_reasoning_consumes_output_budget() -> None:
    provider = QueueLlm(
        LlmResponse(text="", model="deepseek-flash", usage=LlmUsage(), finish_reason="length"),
        _reply('{"action":"reply","sources":[1],"text":"燕麦拿铁我也想听听好不好喝。"}'),
    )
    result = await NudgeExpressionGenerator(provider, model="test").join_group(
        messages=(
            NudgeMessage(message_id="latte", speaker="甲", text="想试燕麦拿铁", candidate=True),
        ),
        persona="",
    )
    assert result.action == "reply"
    assert result.source_ids == ("latte",)
    assert [request.max_output_tokens for request in provider.requests] == [1024, 1536]
    assert all(request.json_mode for request in provider.requests)


async def test_group_nudge_names_two_threads_when_model_output_is_invalid() -> None:
    llm = FakeLlm(_reply('{"action":"reply","sources":[99],"text":"无关内容"}'))
    messages = (
        NudgeMessage(message_id="game", speaker="甲", text="周末想玩桌游", candidate=True),
        NudgeMessage(message_id="pc", speaker="乙", text="我在配电脑", candidate=True),
        NudgeMessage(
            message_id="game-next", speaker="丙", text="我们有五人", reply_to="game", candidate=True
        ),
        NudgeMessage(
            message_id="pc-next", speaker="丁", text="预算呢", reply_to="pc", candidate=True
        ),
    )
    result = await NudgeExpressionGenerator(llm, model="test").join_group(
        messages=messages, persona=""
    )
    assert result.action == "clarify"
    assert result.source_ids == ("game", "pc")
    assert "桌游" in result.text and "电脑" in result.text


async def test_group_nudge_clarifies_two_current_topics() -> None:
    llm = FakeLlm(
        _reply('{"action":"clarify","sources":[1,2],"text":"你是让我看桌游，还是配电脑那句？"}')
    )
    messages = (
        NudgeMessage(message_id="game", speaker="甲", text="周末想玩桌游", candidate=True),
        NudgeMessage(message_id="pc", speaker="乙", text="电脑咋配", candidate=True),
    )
    result = await NudgeExpressionGenerator(llm, model="test").join_group(
        messages=messages, persona=""
    )
    assert result.action == "clarify"
    assert result.source_ids == ("game", "pc")


async def test_nudge_expression_generates_bounded_text() -> None:
    llm = FakeLlm(
        LlmResponse(text="别急，我在看你刚那句呢", model="deepseek-flash", usage=LlmUsage())
    )
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")
    result = await generator.express(history="对方: 这个报错是啥意思", persona="鲸鱼")
    assert result.status == "generated"
    assert "报错" in llm.requests[0].messages[1].content
    assert result.text == "别急，我在看你刚那句呢"


async def test_nudge_expression_rejects_disallowed_or_long_text() -> None:
    """两次都不合格才落兜底；兜底必须是池子里的一句，不是固定台词。"""
    llm = FakeLlm(
        LlmResponse(
            text="这个要收费哦，先发红包再说吧，另外你刚才那句我晚点回你可以吗",
            model="deepseek-flash",
            usage=LlmUsage(),
        )
    )
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")
    result = await generator.express(history="对方: 在吗", persona="鲸鱼", seed="m1")
    # 一次不合格会重试一次，所以是两次调用
    assert len(llm.requests) == 2
    assert result.status == "validation_fallback"
    assert result.text in NUDGE_REPLIES
    assert "嗯，我在听。" not in result.text


async def test_nudge_expression_retries_once_and_recovers() -> None:
    """第一次写太长被拒，第二次收紧了就采用——而不是直接发兜底句。"""
    llm = QueueLlm(
        _reply("对方刚才那一下拍得我有点想笑，不过我得说最近这几天我都挺忙的，可能没法一直陪你"),
        _reply("嗯，被我逮到了"),
    )
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")

    result = await generator.express(history="对方: 在吗", persona="鲸鱼")

    assert len(llm.requests) == 2
    assert result.status == "generated"
    assert result.text == "嗯，被我逮到了"


async def test_nudge_expression_handles_provider_failure() -> None:
    """上游失败不重试（重试也大概率一样），直接落池子。"""
    llm = FakeLlm(LlmCallError("timeout", retryable=True))
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")
    result = await generator.express(history="对方: 你在吗", persona="鲸鱼", seed="m2")
    assert len(llm.requests) == 1
    assert result.status == "provider_fallback"
    assert result.text in NUDGE_REPLIES


async def test_nudge_expression_decline_uses_decline_pool() -> None:
    """被拍太多次时的兜底不能是「我在这儿呢」——那是正常回应的语气。"""
    llm = FakeLlm(_reply("这个要收费哦，先发红包再说吧，另外你刚才那句我晚点回你可以吗"))
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")

    result = await generator.express(history="对方: 在吗", persona="鲸鱼", seed="m3", declined=True)

    assert result.status == "validation_fallback"
    assert result.text in NUDGE_DECLINES


async def test_nudge_expression_fallback_is_stable_per_message_and_varies() -> None:
    """同一条拍一拍永远同一句（可复现），不同消息之间会分散。"""
    llm = FakeLlm(_reply(""))
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")

    first = await generator.express(history="对方: 在吗", persona="鲸鱼", seed="msg-a")
    again = await generator.express(history="对方: 在吗", persona="鲸鱼", seed="msg-a")
    others = {
        (await generator.express(history="对方: 在吗", persona="鲸鱼", seed=f"msg-{index}")).text
        for index in range(10)
    }

    assert first.text == again.text
    assert len(others) > 1


async def test_nudge_expression_uses_no_context_fallback() -> None:
    llm = FakeLlm(_reply("unused"))
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")
    result = await generator.express(history="   ", persona="鲸鱼", seed="m4")
    assert result.status == "no_context"
    assert result.text in NUDGE_REPLIES
    assert llm.requests == []


async def test_nudge_expression_redacts_history_before_truncating() -> None:
    llm = FakeLlm(LlmResponse(text="我听着呢", model="deepseek-flash", usage=LlmUsage()))
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")
    phone = "13800138000"

    await generator.express(history=phone + "x" * 1590, persona="鲸鱼")

    prompt = llm.requests[0].messages[1].content
    assert phone not in prompt
    assert phone[1:] not in prompt
    assert "«已隐去»" in prompt
    assert len(prompt) <= 1600


async def test_nudge_expression_redacts_persona_and_rejects_sensitive_output() -> None:
    email = "sample@example.com"
    llm = FakeLlm(LlmResponse(text=f"你刚提到 {email}", model="deepseek-flash", usage=LlmUsage()))
    generator = NudgeExpressionGenerator(llm, model="deepseek-flash")

    result = await generator.express(history="对方：在吗", persona=f"鲸鱼，邮箱 {email}", seed="m5")

    assert email not in llm.requests[0].messages[0].content
    assert result.status == "validation_fallback"
    assert email not in result.text


def test_both_fallback_pools_stay_dehumanized_and_free_of_money() -> None:
    """兜底句会被最频繁地看到，所以模板池的两条红线在这里守一次。"""
    banned = ("收费", "付费", "打钱", "红包", "转账", "付款", "支付", "¥", "￥", "$")
    for pool in (NUDGE_REPLIES, NUDGE_DECLINES):
        assert pool
        for line in pool:
            assert 0 < len(line) <= 32
            assert not any(word in line for word in banned)
            # 不许自我介绍成程序/助手
            assert "助手" not in line
            assert "AI" not in line
            assert "模型" not in line
