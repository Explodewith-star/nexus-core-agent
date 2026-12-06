"""「这一轮该不该用语音说」的判据与装配。

领域判据是纯函数（可回放），因此这里只断言判定与 ``ext.voice`` 的落地，
不涉及任何通道/声卡行为。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from nexus.modules.conversation.application.reply import ReplyDraft
from nexus.modules.conversation.application.reply_pipeline import ReplyOutcome
from nexus.modules.conversation.application.response import ResponseContext, build_response
from nexus.modules.conversation.domain.output_policy import (
    DisclosureDecision,
    DisclosureScope,
    OutputPolicyDecision,
)
from nexus.modules.conversation.domain.participation import (
    ParticipationDecision,
    ParticipationReason,
)
from nexus.modules.conversation.domain.quiet_hours import QuietHours
from nexus.modules.conversation.domain.voice_policy import (
    VoiceConfig,
    VoiceReason,
    decide_voice,
    is_speakable,
    requested_modality,
)
from nexus.shared.application.llm import LlmUsage

NOW = datetime(2026, 11, 23, 14, 0, tzinfo=timezone(timedelta(hours=8)))  # 北京时间下午两点
USAGE = LlmUsage(input_tokens=100, cached_tokens=0, output_tokens=20)


def _decide(
    text: str,
    *,
    kind: str = "direct",
    message_id: str = "m1",
    hour: int = 14,
    **config: object,
) -> VoiceReason:
    base: dict[str, object] = {"enabled": True, "probability_percent": 100}
    base.update(config)
    return decide_voice(
        text=text,
        conversation_kind=kind,
        message_id=message_id,
        now=NOW.replace(hour=hour),
        config=VoiceConfig(**base),  # type: ignore[arg-type]
    )


def test_disabled_never_speaks() -> None:
    assert _decide("今晚吃火锅吗", enabled=False) is VoiceReason.DISABLED


def test_group_uses_voice_policy() -> None:
    assert _decide("今晚吃火锅吗", kind="group") is VoiceReason.OK
    assert _decide("今晚吃火锅吗", kind="unsupported") is VoiceReason.NOT_DIRECT


def test_length_window() -> None:
    assert _decide("嗯") is VoiceReason.TOO_SHORT
    assert _decide("好" * 80) is VoiceReason.TOO_LONG


def test_quiet_hours_keep_it_as_text() -> None:
    reason = decide_voice(
        text="今晚吃火锅吗",
        conversation_kind="direct",
        message_id="m1",
        now=NOW.replace(hour=1),
        config=VoiceConfig(
            enabled=True,
            probability_percent=100,
            quiet_hours=QuietHours(start_hour=23, end_hour=8),
        ),
    )
    assert reason is VoiceReason.QUIET_HOURS


def test_commands_and_urls_are_not_read_out_loud() -> None:
    assert not is_speakable("先看 df -h，再 kill 掉那个进程")
    assert not is_speakable("见 https://example.com/a/b")
    assert not is_speakable("redis memory usage reached 92 percent today")
    assert is_speakable("今晚吃火锅吗，要不要辣锅")


def test_sample_is_stable_per_message() -> None:
    first = _decide("今晚吃火锅吗", probability_percent=40, message_id="msg-abc")
    again = _decide("今晚吃火锅吗", probability_percent=40, message_id="msg-abc")
    assert first is again
    assert _decide("今晚吃火锅吗", probability_percent=0) is VoiceReason.SAMPLED_OUT


def test_ok_reason_is_reported() -> None:
    assert _decide("今晚吃火锅吗") is VoiceReason.OK


# ------------------------------------------------------------------ 装配


def _outcome(text: str) -> ReplyOutcome:
    return ReplyOutcome(
        decision=ParticipationDecision(
            should_reply=True,
            reason=ParticipationReason.DIRECT_MESSAGE,
            message_id="m1",
            estimated_cost=5,
            confidence=1.0,
        ),
        draft=ReplyDraft(text=text, model="deepseek-flash", usage=USAGE, latency_ms=10),
        policy=OutputPolicyDecision(allowed=True, decision=DisclosureDecision.ALLOW),
    )


def _context(**overrides: object) -> ResponseContext:
    base: dict[str, object] = {
        "tenant_id": "t1",
        "workspace_id": "w1",
        "conversation_id": "c1",
        "scope": DisclosureScope.CURRENT_CONVERSATION,
        "created_at": NOW,
        "idempotency_key": "resp:c1:abc",
        "channel_type": "wechat_desktop",
        "channel_instance_id": "wx-1",
        "max_chars": 200,
    }
    base.update(overrides)
    return ResponseContext(**base)  # type: ignore[arg-type]


def test_voice_hint_lands_in_ext_without_touching_content_parts() -> None:
    response = build_response(
        outcome=_outcome("今晚吃火锅吗"),
        context=_context(voice={"mode": "voice", "reason": "voice_ok"}),
        usage=USAGE,
        latency_ms=10,
    )

    assert response.ext is not None
    assert response.ext["voice"] == {"mode": "voice", "reason": "voice_ok"}
    # 正文仍然是 text 段：这是「怎么说」的提示，不是另一份内容。
    assert response.content_parts is not None
    assert response.content_parts[0].root.type == "text"


def test_no_voice_hint_means_no_ext_key() -> None:
    response = build_response(outcome=_outcome("今晚吃火锅吗"), context=_context())
    assert response.ext is None or "voice" not in response.ext


def test_explicit_voice_requests_are_not_substring_matches() -> None:
    assert requested_modality("请用语音回我：给我讲个笑话") == "voice"
    assert requested_modality("发文字，我稍后看") == "text"
    assert requested_modality("用语音回我，不要发语音") == "text"
    assert requested_modality("他说用语音回我") == ""
    assert requested_modality("“用语音回我”是什么意思") == ""
    assert requested_modality("别用语音回我") == "text"
    assert requested_modality("@大肥鱼\u2005用语音回我：吃了吗", wechat_mention=True) == "voice"
    assert requested_modality("@大肥鱼\u2005用语音回我一句", wechat_mention=True) == "voice"
    assert requested_modality("用语音回一句。") == "voice"
    assert requested_modality("他说用语音回我一句") == ""
    assert requested_modality("@大肥鱼 用文字回我：吃了吗", wechat_mention=True) == "text"
    assert requested_modality("@大肥鱼\u2005用语音回我：吃了吗") == ""


def test_direct_voice_requests_accept_only_the_supplied_name_as_an_address() -> None:
    name = "我真的不是肥鱼"
    assert requested_modality(f"{name} 用语音回我：吃了吗", direct_address=name) == "voice"
    assert requested_modality(f"@{name}，请发条语音", direct_address=name) == "voice"
    assert requested_modality(f"{name}：用文字回我", direct_address=name) == "text"
    assert requested_modality(f"{name}说 用语音回我", direct_address=name) == ""
    assert requested_modality("别人 用语音回我", direct_address=name) == ""
