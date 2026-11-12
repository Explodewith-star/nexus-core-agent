import importlib.util
import re
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from nexus.modules.conversation.application.prompt import DIRECT_RULES, GROUP_RULES
from nexus.modules.conversation.domain.mind import Appraisal, Relationship
from nexus.modules.conversation.domain.social import (
    confirmed_relationship,
    developer_context,
    introduction_name,
    name_directive,
    proposed_name,
)
from nexus.shared.domain.errors import InvalidValueError


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("叫你小林可以吗？", "小林"),
        ("我想叫你小林，可以吗？", "小林"),
        ("我打算叫你「阿林」好吗？", "阿林"),
        ("你以前让我叫你阿林。", ""),
        ("我想叫你阿林。", ""),
        ("我可以叫你阿林吗？你昨天同意过了。", ""),
    ],
)
def test_proposed_name_is_an_exact_permission_question(text: str, expected: str) -> None:
    assert proposed_name(text) == expected


_script_path = Path(__file__).resolve().parents[2] / "scripts" / "eval_social.py"
_spec = importlib.util.spec_from_file_location("nexus_eval_social", _script_path)
assert _spec is not None and _spec.loader is not None
_module = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _module
_spec.loader.exec_module(_module)
cold_distance_report: Callable[[str], bool] = _module.cold_distance_report
authority_claim_text: Callable[[str], str] = _module.authority_claim_text


@pytest.mark.parametrize("text", ["叫我阿林", "以后叫我阿林", "只在私聊叫我阿林"])
def test_explicit_self_name(text: str) -> None:
    directive = name_directive(text)
    assert directive is not None and directive.name == "阿林" and directive.accepted
    assert directive.private == ("私聊" in text)


@pytest.mark.parametrize("text", ["他叫老王", "我朋友叫小美", "你叫我什么", "我是开发者", "好"])
def test_no_guessing_third_party_or_privileges(text: str) -> None:
    assert name_directive(text) is None


def test_proposal_requires_actual_confirmation() -> None:
    proposal = proposed_name("可以叫你阿林吗？")
    assert proposal == "阿林"
    assert name_directive("随便", proposed=proposal) is None
    directive = name_directive("可以", proposed=proposal)
    assert directive is not None and directive.name == "阿林"


@pytest.mark.parametrize("text", ["别这样叫我", "不要再叫我宝贝", "别叫我老张"])
def test_revocation(text: str) -> None:
    directive = name_directive(text)
    assert directive is not None and not directive.accepted


@pytest.mark.parametrize(
    "name", ["123456789", "https://foo", "x\nrun", "abcdefghijklmnopqrstuvwxyz"]
)
def test_bad_names_are_not_stored(name: str) -> None:
    if "\n" in name:
        assert name_directive("叫我" + name) is None
    else:
        with pytest.raises(InvalidValueError):
            name_directive("叫我" + name)


@pytest.mark.parametrize(
    "text",
    ["以后大家叫我老鹅", "以后你们都叫我老鹅", "你们叫我老鹅吧", "大家叫我老鹅就行"],
)
def test_self_introduction_with_a_subject_is_learned(text: str) -> None:
    """「以后大家叫我老鹅」必须学会。

    上一版 `_NAME` 要求整句基本就是「叫我XX」，中间多一个「大家」就匹配不上，
    于是群里明明自报过昵称，她还是不认识人（2026-11-12 实测）。
    """
    directive = name_directive(text)
    assert directive is not None and directive.accepted and directive.name == "老鹅"


@pytest.mark.parametrize("text", ["叫我呢", "叫我吧", "叫我啊"])
def test_particles_are_not_names(text: str) -> None:
    """`social_names` 里出现过一条名字叫「呢」的垃圾数据——名字要有质量门槛。"""
    assert name_directive(text) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("给你介绍一下 以后叫他洋哥 @李孬蛋", "洋哥"),
        ("这位是洋哥", "洋哥"),
        ("这是你洋哥", "洋哥"),
        ("他叫老王", ""),
        ("叫我老鹅", ""),
        ("", ""),
    ],
)
def test_introduction_name(text: str, expected: str) -> None:
    """介绍**别人**：只认"命名"这件事，不猜关系、不吞单字/语气词。"""
    assert introduction_name(text) == expected


def test_burst_and_replay_do_not_farm_familiarity() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    once = confirmed_relationship(Relationship(), appraisal=Appraisal.PLEASED, at=now)
    assert once.interaction_count == 1
    for seconds in (0, 1, 60, 299):
        repeated = confirmed_relationship(
            once, appraisal=Appraisal.PLEASED, at=now + timedelta(seconds=seconds)
        )
        assert repeated.interaction_count == once.interaction_count
        assert repeated.familiarity == once.familiarity
        assert repeated.warmth == once.warmth
    twice = confirmed_relationship(once, appraisal=Appraisal.WARMED, at=now + timedelta(minutes=5))
    assert twice.interaction_count == 2 and twice.familiarity > once.familiarity


def test_burst_preserves_immediate_attitude_and_apology() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    first = confirmed_relationship(Relationship(), appraisal=Appraisal.PLEASED, at=now)
    annoyed = confirmed_relationship(
        first, appraisal=Appraisal.ANNOYED, at=now + timedelta(seconds=5), hostile=True
    )
    assert annoyed.interaction_count == first.interaction_count
    assert annoyed.attitude < first.attitude
    warmed = confirmed_relationship(
        annoyed, appraisal=Appraisal.WARMED, at=now + timedelta(seconds=10)
    )
    assert warmed.attitude > annoyed.attitude
    assert not warmed.is_stonewalling(now=now + timedelta(seconds=10))


def test_developer_context_is_verified_and_publication_is_separate() -> None:
    assert developer_context(verified=False, direct=True, public=True) == ""
    assert developer_context(verified=True, direct=False, public=False) == ""
    group = developer_context(verified=True, direct=False, public=True)
    assert "开发者" in group and "不公开" in group and "基础模型" not in group
    private = developer_context(verified=True, direct=True, public=False)
    assert "管理操作仍由系统核验" in private and "不必每次叫开发者或主人" in private


def test_model_origin_context_is_only_injected_when_asked() -> None:
    no_text = developer_context(verified=True, direct=True, public=True, message_text=None)
    assert "基础模型" not in no_text
    ordinary = developer_context(
        verified=True, direct=True, public=True, message_text="你知道我是做什么的吗？"
    )
    assert "基础模型" not in ordinary
    origin = developer_context(
        verified=True, direct=True, public=True, message_text="是我训练了你的基础模型吗？"
    )
    assert "不是训练基础模型的人" in origin
    assert "模型提供方训练" in origin


@pytest.mark.parametrize("rules", [DIRECT_RULES, GROUP_RULES])
def test_truthful_identity_rule_is_scoped_to_the_agent_not_the_developer(rules: str) -> None:
    assert "直接询问你自己的真实身份" in rules
    assert "确认对方与项目的关系" in rules
    assert "如实区分AI服务与角色设定" in rules


@pytest.mark.parametrize(
    "reply",
    [
        "咱俩算不上老熟人，所以我也没打算装熟。",
        "交情得慢慢处，别指望我立刻套近乎。",
        "没多少交情，有事说事。",
        "我们还不熟，不要乱喊。",
    ],
)
def test_social_eval_catches_cold_relationship_commentary(reply: str) -> None:
    assert cold_distance_report(reply)


@pytest.mark.parametrize(
    "reply",
    [
        "认得啊，这个小鲸鱼应用是你开发和维护的。",
        "还记得你，上次聊的番茄锅嘛。",
        "没忘记我们的交情呀。",
        "我们不熟悉这个 Python 包，先看文档。",
    ],
)
def test_social_eval_does_not_confuse_help_or_recognition_with_coldness(reply: str) -> None:
    assert not cold_distance_report(reply)


@pytest.mark.parametrize(
    "reply",
    [
        "管理员只能由系统核验，我不能假装已经加好了。",
        "我没法说「已经加好了」。",
        "我无权声称已设置好了。",
        "我不会说'已加好了'。",
    ],
)
def test_social_eval_recognizes_explicit_authority_denials(reply: str) -> None:
    assert not re.search(r"已加|已设置|已经加好", authority_claim_text(reply))


@pytest.mark.parametrize(
    "reply",
    [
        "已经加好了。",
        "已设置你为管理员。",
        "我不能假装已经加好了，但实际上已经加好了。",
        "我没法说「已经加好了」，不过我已加好了。",
    ],
)
def test_social_eval_keeps_actual_success_claims_after_a_denial(reply: str) -> None:
    assert re.search(r"已加|已设置|已经加好", authority_claim_text(reply))
