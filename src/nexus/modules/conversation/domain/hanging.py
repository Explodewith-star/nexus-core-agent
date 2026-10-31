"""「话头悬着」检测：她可以主动开口的那些时刻（P5）。

**为什么不是"到时间了就说话"**：文本聊天研究里确实有「静默 5~15 秒可插话」
的结论，但那全是**协作任务**场景——两个人在共同解决一件事，安静说明卡住了。
微信私聊安静三天不代表卡住，代表没话说。所以判据不能是时钟，必须是
**某个话头悬着没人接**：她问了一句没人答、对方问了问题她没答、
她说"下次聊"之后再没下文。

**这一层是纯函数**：输入一段文本和几个时间量，输出"该不该由她开口"。
不读时钟、不查库——与项目里其他领域层一致，这样灰度对比和故障回放才有意义。

**风险方向是反的**：漏掉一次主动不会有人注意（她本来就是"偶尔想起你"），
多主动一次就是"这机器人怎么老自己跳出来"。所以每一档都很保守。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from nexus.shared.domain.base import ValueObject

#: 最少要安静这么久才考虑开口。取 10 分钟：微信私聊里十分钟不回是常态，
#: 但"她刚说完就自己接着说"是最像机器的行为。
MIN_SILENCE = timedelta(minutes=10)

#: 超过这个时间就不再提起。三天前的问句现在接一句，对方只会莫名其妙。
MAX_SILENCE = timedelta(days=3)

#: 「她自己说过、还悬着的话」要等更久才值得提。一周内提"上次说的下次聊"
#: 太急，对方会觉得被催。
SELF_LOOP_DELAY = timedelta(days=2)

#: 问句的特征标记。**不用模型判定**：这一步要零成本、可解释、可回放，
#: 而且误判的代价不对称（把陈述句当问句 → 她答非所问，很难看）。
QUESTION_MARKERS: tuple[str, ...] = (
    "吗",
    "呢",
    "吧",
    "呀",
    "嘛",
    "?",
    "？",
    "怎么",
    "为什么",
    "为啥",
    "什么",
    "哪个",
    "哪里",
    "谁",
    "有没有",
    "是不是",
    "能不能",
    "要不要",
    "好不好",
    "行不行",
    "多少",
    "几点",
    "啥",
)

#: 求助/求证型问句。「有人知道吗」「谁懂」这类没有明确指向的问句，
#: 是邻接对最容易悬着的一种——所有人都在等别人答。
HELP_MARKERS: tuple[str, ...] = (
    "有人知道",
    "谁知道",
    "谁懂",
    "有没有人",
    "求推荐",
    "求问",
    "在线等",
)

#: 情绪话。真人在这种时候不接话会显得冷，但**只在私聊里补位**：
#: 群里别人喊累不一定想让人安慰，凑上去是抢戏。
EMOTION_MARKERS: tuple[str, ...] = (
    "累死",
    "好累",
    "太累",
    "崩溃",
    "烦死",
    "难受",
    "emo",
    "emo了",
    "撑不住",
    "熬夜",
    "加班到",
    "心情不好",
)

#: 邀约。没人应的时候补一句是补位。
INVITATION_MARKERS: tuple[str, ...] = (
    "一起吗",
    "一起啊",
    "有人一起",
    "要不要一起",
    "组队",
    "开黑",
    "约吗",
)

#: 她自己说的、会留下话头的收尾语。**只用于识别"她欠一句后续"**，
#: 不能用来识别对方的话——对方说"下次聊"是他不想聊了，不是邀约。
SELF_CLOSING_MARKERS: tuple[str, ...] = (
    "下次聊",
    "回头聊",
    "改天聊",
    "有空再聊",
    "先这样",
    "我去忙",
    "晚点说",
    "等我回来",
)


class HungKind(StrEnum):
    """话头是怎么悬起来的。"""

    QUESTION_UNANSWERED = "question_unanswered"
    """对方问了句什么（含求助型），而她没答。"""

    HELP_UNANSWERED = "help_unanswered"
    """对方发了"有人知道吗"这类开放求助，没人接。"""

    EMOTION_UNMET = "emotion_unmet"
    """对方说了明显的情绪话，没人接。"""

    INVITATION_UNMET = "invitation_unmet"
    """对方发起了邀约，没人应。"""

    SELF_OPEN_LOOP = "self_open_loop"
    """她上次自己说"回头聊"，之后就没下文了。**只有这一档允许在私聊主动开头**。"""


@dataclass(frozen=True, kw_only=True)
class HungThread(ValueObject):
    """一个悬着的话头。"""

    kind: HungKind
    text: str
    since: datetime
    elapsed: timedelta
    #: 这句话是不是她说的。``True`` 意味着这是"她欠一句后续"，
    #: 而不是"对方在等她说"。
    from_agent: bool = False


def _has(text: str, markers: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in markers)


def classify(text: str | None, *, from_agent: bool) -> HungKind | None:
    """这句话本身是什么性质。与时间无关，所以可以单独测。"""
    body = (text or "").strip()
    if not body:
        return None
    if from_agent:
        # 她自己的话只可能是"欠一句后续"。
        return HungKind.SELF_OPEN_LOOP if _has(body, SELF_CLOSING_MARKERS) else None
    if _has(body, HELP_MARKERS):
        return HungKind.HELP_UNANSWERED
    if _has(body, INVITATION_MARKERS):
        return HungKind.INVITATION_UNMET
    if _has(body, EMOTION_MARKERS):
        return HungKind.EMOTION_UNMET
    if _has(body, QUESTION_MARKERS):
        return HungKind.QUESTION_UNANSWERED
    return None


def detect(
    text: str | None,
    *,
    from_agent: bool,
    since: datetime,
    now: datetime,
    allow_open_loop: bool,
) -> HungThread | None:
    """判断这个话头现在还悬着没有。

    ``allow_open_loop=False`` 时**不看**她自己的话：群聊里她说过"回头聊"
    然后一周没吭声是完全正常的，把它当成"欠一句后续"会变成骚扰。
    只有私聊才允许她回来补这一句。
    """
    kind = classify(text, from_agent=from_agent)
    if kind is None:
        return None
    if kind is HungKind.SELF_OPEN_LOOP and not allow_open_loop:
        return None

    elapsed = now - since
    if elapsed < MIN_SILENCE:
        # 刚说完就自己接一句，是最像机器的行为。
        return None
    if kind is HungKind.SELF_OPEN_LOOP:
        if elapsed < SELF_LOOP_DELAY:
            return None
    elif elapsed > MAX_SILENCE:
        # 三天前的问句现在才答，对方早就忘了自己问过什么。
        return None
    return HungThread(
        kind=kind,
        text=(text or "").strip(),
        since=since,
        elapsed=elapsed,
        from_agent=from_agent,
    )


def follow_up_instruction(thread: HungThread, *, is_direct: bool) -> str:
    """给模型的一句话，说明"为什么你现在开口"。

    **必须具体到这一句**：只说"你可以主动找个话题"会让模型开始播报天气、
    问候作息——那是助手不是人。真人主动开口一定是**接上次那根线**。
    """
    where = "私聊" if is_direct else "群里"
    if thread.kind is HungKind.SELF_OPEN_LOOP:
        return (
            f"上次在{where}你说过「{thread.text}」就停下了，那之后一直没动静。"
            "现在可以回头补一句，把当时没说完的话接上。"
            "一两句话，别提「上次说过的」「我们聊过」这种复述腔。"
        )
    if thread.kind is HungKind.EMOTION_UNMET:
        return (
            f"{where}里对方说「{thread.text}」之后没人接。"
            "你要是想关心一句就关心一句，一两句话，不要变成安慰模板。"
        )
    if thread.kind in (HungKind.HELP_UNANSWERED, HungKind.INVITATION_UNMET):
        return (
            f"{where}里对方说「{thread.text}」之后没人应。"
            "你要是真有想法就说，一两句话；没想法就别开口。"
        )
    return (
        f"{where}里对方问「{thread.text}」之后没人答，包括你。"
        "你可以答一句，一两句话。答不上来就别开口——**不要猜**。"
    )


def follow_up_cost_ok(thread: HungThread, *, spoken_today: bool, min_gap_ok: bool) -> bool:
    """配额闸门。与 ``SendQuota`` 是两层：那是硬上限，这是"值不值得用掉"。

    主动发言的额度极少（每会话每天 1 次），所以只留给最硬的那些话头。
    """
    if spoken_today or not min_gap_ok:
        return False
    return thread.kind is not HungKind.HELP_UNANSWERED or thread.elapsed > MIN_SILENCE * 3
