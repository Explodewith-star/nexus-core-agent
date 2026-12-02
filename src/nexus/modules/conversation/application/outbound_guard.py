"""出站校验（G3）：工具查到了，回复就必须对得上。

**为什么工具层修不掉这类问题**：工具返回的是数据，最终仍是模型写。实测过三种
"数据对、话不对"：

1. 工具回了 108 字原文，模型凭记忆复述成 96 字，还少一行——看起来像背诵，
   其实抄错；
2. 工具明确回了"找到了"，模型照样答"我记不太清了"（诚实性倒挂：它不敢确定
   自己拿到的是不是同一件事）；
3. 正文里把内部表示 ``成员2`` 直接发了出去（12:32 真机）。

这三种都不是提示词能修的——它们都是"模型已经写完，但写出来的东西和查到的
事实不一致"。所以校验放在**出站前**，且只用确定性规则。

纯函数：不读时钟、不查库、只做文本比对与替换。替换必须**可解释**——
每次改动都留一行 WARNING，否则"她突然改口"会变成无法追查的黑箱。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

import structlog

from nexus.modules.conversation.application.agent_loop import ToolOutcome

_log = structlog.get_logger(__name__)

#: 内部表示泄漏：群里没有昵称的人被渲染成 ``成员2``。
_MEMBER_PLACEHOLDER = re.compile(r"成员\s*\d+")

#: "我记不清"这类空话。工具明明回了原文还这么说，属于自相矛盾。
_EMPTY_CLAIM = re.compile(
    r"(记不清|记不太清|记不住|不记得|没印象|没有印象|想不起来|查不到|没查到|没有记录|没记过)"
)

#: 背诵场景的字数下限放宽。上限之外再留一点余量给"这是你教我的"这类前言。
RECITE_HEADROOM = 80

#: 背诵场景的字数下限本身。比群聊 200 字上限高一截，否则放宽了也没用。
RECITE_MIN_CHARS = 600


def _payload(outcome: ToolOutcome) -> dict[str, object]:
    """从"以下是查询结果…"那段包装里取出 JSON。

    取不出就当没有——校验是增强项，一次解析失败不该让整条回复失败。
    """
    text = outcome.payload or ""
    index = text.find("{")
    if index < 0:
        return {}
    try:
        parsed = json.loads(text[index:])
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _normalize(text: str) -> str:
    """比对用归一：只留中文与字母数字。

    引号、标点、换行在模型复述时必然变动，逐字符比较会把"抄对了但换了引号"
    判成抄错，然后被替换成原文——那反而让回复变得机械。归一后只比实质字符。
    """
    return "".join(char for char in text if char.isalnum())


@dataclass(frozen=True, slots=True)
class GuardResult:
    text: str
    parts: tuple[str, ...] = ()
    """被改动过时为 ``()``：改完的正文与原来的分条边界不再对应。"""

    changed: bool = False
    reason: str = ""

    def apply_to_parts(self, parts: tuple[str, ...]) -> tuple[str, ...]:
        return () if self.changed else parts


def recite_char_budget(base: int, *, asks: bool) -> int:
    """背诵场景的字数上限。

    群聊上限 200 字，而"一个人的坚持会有多难"那段是 255 字——实测两次都恰好
    卡在 200 字被剪断（09:48 停在「而如今！」，16:58 停在「我的心中剩下坚持。」）。
    这不是"写太长"，是上限根本装不下要背的东西。

    只在**对方明确要她背**时放宽：无差别放宽等于放弃群聊的长度分寸。
    """
    if not asks:
        return base
    return max(base, RECITE_MIN_CHARS)


def scrub_internal_placeholders(text: str) -> GuardResult:
    """把内部占位符换成"有人"。

    ``成员2`` 是渠道侧给"没有昵称的群成员"的临时编号，它属于内部表示，
    发出去对方看到的是"成员2说他要来"——既不知道是谁，也暴露了这本是机器拼的。
    """
    if not text or not _MEMBER_PLACEHOLDER.search(text):
        return GuardResult(text=text)
    cleaned = _MEMBER_PLACEHOLDER.sub("有人", text)
    _log.warning("outbound_guard.placeholder_scrubbed", before=text[:60])
    return GuardResult(text=cleaned, changed=True, reason="internal_placeholder")


def quote_fidelity(text: str, outcomes: tuple[ToolOutcome, ...]) -> GuardResult:
    """工具查到原文时，回复必须逐字包含它。

    两条判据都来自真机：

    * **抄错**：回了 ``verbatim=True`` 的 108 字，回复只有 96 字且少一行；
    * **不敢认**：回了 ``found=True``，回复说"我记不太清了"。

    命中任意一条就用原文顶上。用原文而不是"再问一次模型"：结论已经拿到了，
    再问一次只是多一次可能又抄错的调用，还多花钱。
    """
    for outcome in outcomes:
        if outcome.name != "recall_quote":
            continue
        payload = _payload(outcome)
        if not payload.get("found"):
            continue
        body = payload.get("body")
        if not isinstance(body, str) or not body.strip():
            continue
        needle = _normalize(body)
        if not needle:
            continue
        if needle in _normalize(text) and not _EMPTY_CLAIM.search(text):
            continue
        _log.warning(
            "outbound_guard.quote_replaced",
            kind=str(payload.get("kind", "")),
            verbatim=bool(payload.get("verbatim")),
            reply_chars=len(text),
            body_chars=len(body),
            empty_claim=bool(_EMPTY_CLAIM.search(text)),
        )
        lead = _recite_lead(text, body)
        return GuardResult(text=lead, changed=True, reason="quote_fidelity")
    return GuardResult(text=text)


def _recite_lead(reply: str, body: str) -> str:
    """替换时保留她自己的开场（「嗯，我背过——」），别把人格抹平成纯文本。

    只在开场足够短时才保留：长开场多半是她自己写了半截内容，留着会和原文打架。
    """
    stripped = (reply or "").strip()
    if not stripped or len(stripped) > 20:
        return body
    for mark in ("——", "：", ":", "，"):
        if stripped.endswith(mark):
            return stripped + body
    return body


def relationship_reply(outcome: ToolOutcome, max_chars: int) -> tuple[str, tuple[str, ...]]:
    payload = _payload(outcome)
    if payload.get("error"):
        return "我这会儿没查清，等会儿再聊这个？", ()
    mode = payload.get("mode")
    people = payload.get("people")
    if not isinstance(people, list) or not people:
        if mode == "person":
            return "你说的是哪位？可以点一下他。", ()
        if mode == "affinity":
            return "我现在还说不上跟谁最聊得来。", ()
        return "我一时想不起跟谁聊得比较多。", ()
    shown = [
        item for item in people if isinstance(item, dict) and isinstance(item.get("name"), str)
    ][:3]
    if not shown:
        return "我一时想不起该怎么称呼他们。", ()
    if mode == "person" and not shown[0].get("chatted"):
        reply = f"我在群里见过{shown[0]['name']}，直接聊得比较少。"
        return (reply if len(reply) <= max_chars else "在群里见过，聊得比较少。"), ()
    if mode == "affinity":
        prefix = "比较聊得来的有"
    elif mode == "person":
        prefix = "我在群里聊过"
    elif not shown[0].get("chatted"):
        prefix = "在群里见过"
    else:
        prefix = "比较熟的有"
    for count in range(len(shown), 0, -1):
        group = "、".join(person["name"] for person in shown[:count])
        more = bool(payload.get("has_more")) or len(people) > count
        base = prefix + group + ("，先举这几位，还有其他人。" if more else "。")
        if len(base) <= max_chars:
            break
    else:
        return "一时说不全，回头慢慢聊。", ()
    if mode in ("affinity", "person"):
        for person in shown[:count]:
            topic, source = person.get("topic"), person.get("source_id")
            if isinstance(topic, str) and isinstance(source, str) and topic and source:
                extra = f"我跟{person['name']}之前聊过{topic}。"
                if len(base + extra) <= max_chars:
                    return base + extra, (source,)
    return base, ()


def _acquaintance_sample(
    question: str,
    outcomes: tuple[ToolOutcome, ...],
    max_chars: int,
) -> GuardResult | None:
    if not any(phrase in question for phrase in ("认识谁", "认识哪些", "认识哪几", "认识的人")):
        return None
    for outcome in outcomes:
        if outcome.name != "recent_acquaintances":
            continue
        payload = _payload(outcome)
        if not isinstance(payload.get("has_more"), bool):
            continue
        people = payload.get("people")
        if not isinstance(people, list):
            continue
        names = [
            item["name"]
            for item in people
            if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]
        ]
        if not names:
            continue
        intro = "比较熟的有"
        for count in range(min(3, len(names)), 0, -1):
            more = payload["has_more"] or len(names) > count
            suffix = "，还有几位，先说这几个吧。" if more else "。"
            reply = intro + "、".join(names[:count]) + suffix
            if len(reply) <= max_chars:
                return GuardResult(text=reply, changed=True, reason="group_acquaintance_sample")
    return None


def _uncertain_game_reply(
    question: str,
    outcomes: tuple[ToolOutcome, ...],
    *,
    bound_subject: bool,
) -> GuardResult | None:
    # “瓦” is also used in tabletop conversations. This is about the game a
    # particular person was referring to, rather than the general abbreviation.
    if not (
        re.search(r"(?:他|她|那个人|那位).{0,12}(?:玩瓦|打瓦|说的瓦)", question)
        and any(cue in question for cue in ("全称", "什么游戏", "叫什么"))
    ):
        return None
    if bound_subject:
        for outcome in outcomes:
            if outcome.name != "who_is":
                continue
            facts = _payload(outcome).get("known_facts")
            if isinstance(facts, list) and any(
                isinstance(fact, dict)
                and fact.get("predicate") == "game_preference"
                and fact.get("scope") in {"无畏契约", "VALORANT", "阿瓦隆"}
                for fact in facts
            ):
                return None
    return GuardResult(
        text="他说的「瓦」是哪款我不确定。你知道他指的是哪个游戏吗？",
        changed=True,
        reason="game_reference_uncertain",
    )


def guard_outbound(
    text: str,
    outcomes: tuple[ToolOutcome, ...] = (),
    *,
    question: str = "",
    max_chars: int = 200,
    bound_subject: bool = False,
) -> GuardResult:
    """出站前的全部确定性整形。顺序有意义：先修内容，再修占位符。"""
    result = (
        _uncertain_game_reply(question, outcomes, bound_subject=bound_subject)
        or _acquaintance_sample(question, outcomes, max_chars)
        or quote_fidelity(text, outcomes)
    )
    scrubbed = scrub_internal_placeholders(result.text)
    if scrubbed.changed:
        return GuardResult(
            text=scrubbed.text,
            changed=True,
            reason=f"{result.reason}+{scrubbed.reason}" if result.changed else scrubbed.reason,
        )
    return result


__all__ = [
    "RECITE_HEADROOM",
    "RECITE_MIN_CHARS",
    "GuardResult",
    "guard_outbound",
    "quote_fidelity",
    "recite_char_budget",
    "scrub_internal_placeholders",
]
