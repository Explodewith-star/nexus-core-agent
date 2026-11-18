"""教学话 → 事务事实的确定性映射（F4）。

真机（2026-11-17 14:12）：
```
需要你记住我永劫无间的段位      ← 指令，没有值
我是高贵的龙王大人                ← 值，没有对象
```
两条合起来才是一条完整事实。下面每条都钉住"拿不准就不记"。
"""

from __future__ import annotations

from nexus.modules.conversation.domain.knowledge import teaching_fact


def test_rank_teaching_becomes_a_scoped_fact() -> None:
    intent = teaching_fact("需要你记住我永劫无间的段位", "我是高贵的龙王大人")
    assert intent is not None
    assert (intent.predicate, intent.scope) == ("game_rank", "永劫无间")
    # "我是高贵的" 要剥掉，否则渲染出来是"段位 我是高贵的龙王大人"。
    assert intent.value == "高贵的龙王大人"


def test_unknown_game_is_not_guessed() -> None:
    # 没说哪个游戏 → 不记。猜错游戏名比不记更糟。
    assert teaching_fact("需要你记住我的段位", "我是王者") is None


def test_no_attribute_hint_is_not_guessed() -> None:
    assert teaching_fact("我告诉你个事", "我在永劫无间挺强") is None


def test_plain_chat_maps_to_nothing() -> None:
    assert teaching_fact("随便聊聊", "今天好热") is None
