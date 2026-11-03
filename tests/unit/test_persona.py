"""人设文件加载的单元测试。

人设是内容不是代码，但"读不到就悄悄用默认值"是最难查的一类故障：
改了文件、重启、回复风格却没变，排查方向会完全错。所以这里钉住三件事：
读得到、读不到要回退、相对路径能靠仓库根兜住。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nexus.bootstrap.persona import load_persona, resolve_persona_path
from nexus.bootstrap.preferences import load_preferences
from nexus.modules.conversation.application.nudge import NUDGE_DECLINES, NUDGE_REPLIES
from nexus.modules.conversation.application.prompt import (
    DEFAULT_PERSONA,
    DIRECT_RULES,
    GROUP_RULES,
    StableBlocks,
)
from nexus.modules.conversation.domain.preference import match_literal


def test_loads_file_content(tmp_path: Path) -> None:
    path = tmp_path / "p.md"
    path.write_text("你是鲸鱼宝宝。\n", encoding="utf-8")

    assert load_persona(str(path)) == "你是鲸鱼宝宝。"


def test_missing_file_falls_back_to_builtin(tmp_path: Path) -> None:
    """回退本身可以接受，但必须留痕——静默回退等于"改了文件不生效"。"""
    assert load_persona(str(tmp_path / "nope.md")) == DEFAULT_PERSONA


def test_empty_file_falls_back_to_builtin(tmp_path: Path) -> None:
    """空文件比缺失更危险：它会让稳定区校验前的空 persona 一路进到 Prompt。"""
    path = tmp_path / "empty.md"
    path.write_text("   \n\n", encoding="utf-8")

    assert load_persona(str(path)) == DEFAULT_PERSONA


def test_blank_configuration_falls_back() -> None:
    assert load_persona("   ") == DEFAULT_PERSONA


def test_relative_path_resolves_against_repo_root() -> None:
    """相对路径要能靠仓库根兜住：服务可能不在仓库根目录被拉起。

    只认 cwd 的症状是"本地好好的、换个目录启动就退回默认人设"，
    而这条症状只体现在回复风格上，几乎不可能联想到路径。
    """
    path = resolve_persona_path("config/personas/ds_whale.md")

    assert path.name == "ds_whale.md"


def test_shipped_persona_is_loadable_and_mentions_the_nickname() -> None:
    """仓库自带的那份人设必须真的能读出来，且与微信昵称呼应。

    昵称是账号事实（微信客户端里设的），人设得绕着它写。这里只断言"提到了"，
    不断言措辞——措辞会反复改。
    """
    text = load_persona("config/personas/ds_whale.md")

    assert text != DEFAULT_PERSONA
    assert "我真的不是肥鱼" in text
    assert "鲸鱼宝宝" in text


def test_whale_persona_stays_compact_and_keeps_contract_outside_character() -> None:
    text = load_persona("config/personas/ds_whale.md")
    assert len(text) <= 400
    assert "小鲸鱼娘" in text
    assert "不是现实身份" in text
    assert "不真记仇" in text
    assert "不编吃过的饭或行程" in text
    assert "不把人人叫主人" in text
    StableBlocks(rules=GROUP_RULES, persona=text).render()


@pytest.mark.parametrize(
    "message",
    [
        "大肥鱼，在吗",
        "小肥鱼小肥鱼，你是不是又胖了",
        "帮我查一下这个 Python 报错",
        "你是 AI 吗，用的什么模型？",
        "你是不是程序",
        "吃不完可以留到明天",
        "你定就行，我都行",
    ],
)
def test_shipped_preferences_do_not_punish_banter_or_normal_requests(message: str) -> None:
    assert match_literal(message, load_preferences("config/preferences/ds_whale.json")) == {}


def test_malicious_body_shaming_keeps_a_boundary() -> None:
    seeds = load_preferences("config/preferences/ds_whale.json")
    assert match_literal("你胖得像猪", seeds) == {"called-fat": 1.0}


def test_identity_and_authority_contracts_are_consistent_between_scopes() -> None:
    for rules in (GROUP_RULES, DIRECT_RULES):
        assert "如实区分AI服务与角色设定" in rules
        assert "名单或角色只有系统确认执行后" in rules
        assert "不要虚构实际吃饭" in rules


def test_nudge_templates_match_whale_imagery_without_harm_or_transaction() -> None:
    templates = "\n".join((*NUDGE_REPLIES, *NUDGE_DECLINES))
    assert "尾巴" in templates
    assert "小鲸鱼" in templates
    for excluded in ("手都拍红", "两只耳朵", "装死", "少一条命", "收费", "红包", "打钱"):
        assert excluded not in templates
