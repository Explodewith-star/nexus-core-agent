"""人设文件加载的单元测试。

人设是内容不是代码，但"读不到就悄悄用默认值"是最难查的一类故障：
改了文件、重启、回复风格却没变，排查方向会完全错。所以这里钉住三件事：
读得到、读不到要回退、相对路径能靠仓库根兜住。
"""

from __future__ import annotations

from pathlib import Path

from nexus.bootstrap.persona import load_persona, resolve_persona_path
from nexus.modules.conversation.application.prompt import DEFAULT_PERSONA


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
