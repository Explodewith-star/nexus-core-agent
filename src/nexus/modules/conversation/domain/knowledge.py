"""她自己学到的东西：教给她的语录、设定、约定（D1）与分寸判定（D2）。

**为什么要有这一层**：用户实测的原始问题不是"记不住"，而是"教了却只在教它的那个会话里
能用"。11:01 在私聊教了一段诗，11:34 同一秒内——私聊完整背出、群里现编了一句
「不是怕了，是懂了」。同一条消息、同一个模型，差别只在**读侧被会话 ID 挡住**。
所以这里的核心不是存储，而是 **可见性**：`visible()` 决定一条知识能不能在这个会话里被用出来。

纯函数：不读时钟（`now` 显式传入）、不查库、只抛 `DomainError`。这样分寸判定可以重放，
出了"她把不能说的事说出去了"的事故时，能对着当时的输入复算一遍。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from nexus.shared.domain.errors import InvalidValueError


class KnowledgeKind(StrEnum):
    """知识类型。只有 ``QUOTE`` 是**逐字**语义，其余都允许她用自己的话说。"""

    QUOTE = "quote"
    SETTING = "setting"
    RULE = "rule"
    PROMISE = "promise"
    DEFINITION = "definition"
    FACT = "fact"


#: 背诵类：命中就必须逐字返回 `body`，不许生成、不许续写、不许"大意如此"。
#:
#: 今天 11:35 的「续写」就是没有这条约束：她知道个开头，后面全部现编，
#: 而且编得通顺——这是最难被发现的幻觉。
VERBATIM_KINDS: frozenset[KnowledgeKind] = frozenset({KnowledgeKind.QUOTE})


class Sensitivity(StrEnum):
    PUBLIC = "public"
    INTERNAL = "internal"
    PRIVATE = "private"
    SECRET = "secret"  # noqa: S105 - 敏感度档位名，不是口令


class SensitivitySource(StrEnum):
    """判定来自哪一级流水。审计要能回答"为什么这条被上锁了"。"""

    RULE = "rule"
    MODEL = "model"
    USER = "user"


class LockState(StrEnum):
    OPEN = "open"
    CONFIRM = "confirm"
    LOCKED = "locked"


class Consent(StrEnum):
    GRANTED = "granted"
    PENDING = "pending"
    DENIED = "denied"


@dataclass(frozen=True, slots=True)
class KnowledgeEntry:
    """一条她学到的知识。

    ``tenant_id`` / ``channel_instance_id`` / ``agent_id`` 跟着对象走，而不是散在调用点：
    supersede 要靠这三个键 + ``topic`` 找到旧行，少一个就会跨租户改数据。
    """

    tenant_id: str
    channel_instance_id: str
    agent_id: str
    knowledge_id: str
    topic: str
    kind: KnowledgeKind
    body: str
    sensitivity: Sensitivity
    sensitivity_source: SensitivitySource
    lock_state: LockState
    consent: Consent
    taught_by: str
    source_message_id: str
    source_conversation_id: str
    version: int
    valid_from: datetime
    valid_to: datetime | None = None
    instruction_message_id: str | None = None
    audience_grants: tuple[tuple[str, datetime], ...] = ()

    @property
    def verbatim(self) -> bool:
        return self.kind in VERBATIM_KINDS


@dataclass(frozen=True, slots=True)
class TeachingIntent:
    """从一句话里识别出的"她在教我"。

    ``pending`` 为真表示只说了一句"我教你一段话"、正文还没来。实践里用户就是
    分两条发的，所以这个状态须在有限时间内按发起人跨消息延续。
    """

    kind: KnowledgeKind
    body: str
    topic: str
    pending: bool = False


# ── 教学意图识别 ─────────────────────────────────────────────────────────────
#
# 必须是**确定性规则**而不是模型判断：教东西是低频事件，一次误判的代价是
# "她把随口一句玩笑当成永久设定"，而且事后完全无法回溯。规则可以单测、可以审计。

#: 只有**明确说"要背"**的措辞才算 `quote`。这是刻意的：`quote` 走逐字返回、
#: 禁止生成，判宽了会把「记住这个：明天开会」也变成"必须一字不差地说出来"。
_VERB_QUOTE_MARKERS = (
    "教你",
    "背下来",
    "背一下",
    "背一遍",
    "背一段",
    "原话",
    "一字不差",
)

#: 名词侧线索：只说"这段语录/这首诗"不算教学（那也可能是在**索取**，
#: 比如「来一段正能量的仙尊语录」），必须同时有"记住"这类动词才算。
_NOUN_QUOTE_MARKERS = (
    "语录",
    "这段话",
    "这段词",
    "这个段子",
    "这首诗",
    "这首词",
    "歌词",
)

#: 泛化的"记一下"。存成 `fact`——她可以知道，但允许用自己的话说。
#:
#: ``记好了 / 记下 / 记牢 / 记着`` 是 22:00 补的：真机上用户是把"正文"「这段记好了」
#: 「是仙尊励志的语录」**分三条**发的，而那三条一条都没被识别成指令——
#: 于是四行诗彻底没进库，她还回了一句"记牢了"。
_STORE_MARKERS = ("记住", "记一下", "记下来", "记好了", "记下", "记牢", "记着")

_SETTING_MARKERS = (
    "你的设定",
    "你要记住你是",
    "你以后叫",
    "你的名字叫",
    "你叫",
)

_RULE_MARKERS = (
    "以后你",
    "以后都",
    "以后就",
    "不许你",
    "不准你",
    "不要再",
    "记得以后",
)

_PROMISE_MARKERS = ("你答应我", "你保证", "你发誓")

_DEFINITION_MARKERS = ("这个词", "这叫", "意思是")

#: 正文分隔符。用户在真机上就是用冒号把指令和正文分开的。
_BODY_SEPARATORS = ("：", ":")

#: 包裹正文的引号。教语录时用户常常连引号一起粘进来。
_QUOTE_WRAPPERS = (("「", "」"), ("“", "”"), ('"', '"'), ("『", "』"), ("'", "'"))

_MARKER_ONLY = re.compile(r"^.{0,12}(教你|记住|记一下|背一下|记下来).{0,12}$")

#: "你还记得吗"这类**提问**不是教学。判成教学会把它当成一次授知，
#: 把问句里引号括起来的那几个字存成"她学到的原文"（回填脚本真抓到过：
#: 「我教你的那段语录你还记得不，"历经九十四次劫"开头的那段」被存成了
#: 一条 body=「历经九十四次劫」的知识）。
_MEMORY_QUESTION = re.compile(r"还记得|记不记得|记得不|记着吗|背得出|背得下来|忘了没|忘了吗")


def detect_teaching(text: str) -> TeachingIntent | None:
    """识别"这句话在教她东西"，并把可存的正文切出来。

    返回 ``None`` 是**绝大多数消息的正确答案**——只有明确的教学措辞才算。
    刻意不把"长消息"当语录：那样她会把用户随手贴的一段报错信息当"要背下来的东西"。
    """
    raw = (text or "").strip()
    if len(raw) < 3:
        return None
    if _MEMORY_QUESTION.search(raw):
        return None

    kind = _kind_of(raw)
    if kind is None:
        return None

    body = _extract_body(raw)
    if not body:
        # 「我教你一段话」——正文在下一条。标记 pending，由调用方在短窗口内接力。
        if _MARKER_ONLY.match(raw):
            return TeachingIntent(kind=kind, body="", topic=_topic_of("", kind), pending=True)
        return None
    if kind is KnowledgeKind.FACT and len(_lines_of(body)) >= 2:
        # 「记住」+ 多行正文 = 她在贴一段话让你背。单行的"记住这个：明天开会"
        # 仍然按 fact 处理（允许她用自己的话说），多行的几乎没有例外是语录。
        kind = KnowledgeKind.QUOTE
    return TeachingIntent(kind=kind, body=body, topic=_topic_of(body, kind))


def _lines_of(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def _kind_of(text: str) -> KnowledgeKind | None:
    # 顺序即优先级：越具体越先判。「以后你不许…：记住了」里同时有"记住"和"以后你"，
    # 它是一条规矩，不是一条要背下来的东西。
    if any(marker in text for marker in _VERB_QUOTE_MARKERS):
        return KnowledgeKind.QUOTE
    if any(marker in text for marker in _SETTING_MARKERS):
        return KnowledgeKind.SETTING
    if any(marker in text for marker in _PROMISE_MARKERS):
        return KnowledgeKind.PROMISE
    if any(marker in text for marker in _RULE_MARKERS):
        return KnowledgeKind.RULE
    if any(marker in text for marker in _STORE_MARKERS):
        # 「记住这段…语录」= 要背；「记住这个：明天开会」= 知道就行。
        if any(marker in text for marker in _NOUN_QUOTE_MARKERS):
            return KnowledgeKind.QUOTE
        return KnowledgeKind.FACT
    if any(marker in text for marker in _DEFINITION_MARKERS):
        return KnowledgeKind.DEFINITION
    return None


#: 出现在**末尾**就是"指令"而不是"正文"的那几种说法。
_INSTRUCTION_TAIL_MARKERS = (
    *_STORE_MARKERS,
    *_VERB_QUOTE_MARKERS,
    "这段",
)


def _extract_body(text: str) -> str:
    for separator in _BODY_SEPARATORS:
        if separator in text:
            candidate = text.split(separator, 1)[1].strip()
            if candidate:
                return _unwrap(candidate)
    for opening, closing in _QUOTE_WRAPPERS:
        start = text.find(opening)
        end = text.rfind(closing)
        if start != -1 and end > start + 1:
            return text[start + 1 : end].strip()
    return body_before_instruction(text)


def body_before_instruction(text: str) -> str:
    """**正文在前、指令在后**：先把整段话贴出来，末尾再写一句"记住这段…语录"。

    这是 2026-11-17 真机上真正发生过的顺序（13:33 那段四行诗接一句"记住这段…
    语录"）。第一版只处理"指令在前 + 冒号分隔"，于是这条消息识别不出正文，
    走了"等下一句"的 pending 分支——**教了个空气，而她还回一句"记住了"**，
    比不回更糟。

    另一个必须用的地方：**被引用的那段话本身可能就带着指令尾行**。
    13:43 对方引用自己 13:33 那条（诗 + "记住这段…语录"）再问"背会了吗"，
    引用内容里就带着那句指令；不剥掉的话她会连"记住这段十分正能量的仙尊语录"
    一起背出来。
    """
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return ""
    tail = lines[-1]
    if not any(marker in tail for marker in _INSTRUCTION_TAIL_MARKERS):
        return ""
    return "\n".join(lines[:-1]).strip()


def _unwrap(text: str) -> str:
    for opening, closing in _QUOTE_WRAPPERS:
        if text.startswith(opening) and text.endswith(closing) and len(text) > 2:
            return text[1:-1].strip()
    return text


def topic_of(body: str, kind: KnowledgeKind) -> str:
    """话题键：归一化成"以后还能用同一把钥匙打开"的样子。

    没有用模型的摘要当 topic —— 那会让同一条知识两次教出来变成两条 ACTIVE 记录。
    取正文最前面一小段、去掉标点与空白，确定、可复现。
    """
    return _topic_of(body, kind)


def kind_of(text: str) -> KnowledgeKind | None:
    """这句话若在教她东西，是哪一类；不是教学则 ``None``。

    只判类型不切正文——批内配对要用它区分"纯指令"和"自带正文的完整教学"。
    """
    return _kind_of((text or "").strip())


def body_of(text: str) -> str:
    """这句话里能拿出来的正文（切不出来就是空串）。"""
    return _extract_body((text or "").strip())


def _topic_of(body: str, kind: KnowledgeKind) -> str:
    source = body or kind.value
    cleaned = _TOPIC_STRIP.sub("", source)
    if not cleaned:
        cleaned = kind.value
    return cleaned[:24]


#: 只保留汉字、字母、数字——标点与空白在不同消息里不稳定（有的带书名号、有的不带），
#: 留着它们会让"同一段话教两次"变成两条 ACTIVE 记录。
_TOPIC_STRIP = re.compile(r"[^\w\u4e00-\u9fff]+")


# ── 敏感度与锁 ───────────────────────────────────────────────────────────────

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"密码|口令|私钥|密钥|验证码|token", re.IGNORECASE),
    re.compile(r"别告诉(别人|任何人)|不要说出去|不能外传|保密|这是秘密|只告诉你"),
    re.compile(r"身份证|银行卡|社保号|驾驶证"),
)

_PRIVATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"工资|薪资|薪水|收入|年薪|奖金|提成|存款|负债|贷款|欠"),
    re.compile(r"病历|诊断|手术|住院|抑郁|焦虑症|吃药|体检结果"),
    re.compile(r"离婚|分手|吵架|家暴|出轨|彩礼|婆媳"),
    re.compile(r"住址|家庭住址|门牌|小区|几号楼"),
    re.compile(r"生日|年龄|手机号|微信(号|ID)|联系方式"),
)

_INTERNAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"会议|开会|评审|排期|上线|发布|需求|甲方|客户|合同|报价|预算|汇报|绩效|裁员"),
    re.compile(r"行程|航班|车次|酒店|出差|请假|面试|跳槽"),
    re.compile(r"同事|老板|领导|上司|下属|团队"),
)


def classify_sensitivity(
    body: str, kind: KnowledgeKind, *, forbidden: bool = False
) -> tuple[Sensitivity, SensitivitySource]:
    """三级流水的第一、二级（规则）。

    ``forbidden`` 由调用方用 ``knowledge.api`` 的隐私黑名单算好传进来——
    领域层不 import 别的模块，但判定顺序必须在这里固定，否则"谁先判"会漂。

    第三级（模型顺带产出）不在这里：它发生在抽取调用里，落库时把
    ``SensitivitySource.MODEL`` 写进去即可。
    """
    text = body or ""
    if forbidden or any(pattern.search(text) for pattern in _SECRET_PATTERNS):
        return Sensitivity.SECRET, SensitivitySource.RULE
    if any(pattern.search(text) for pattern in _PRIVATE_PATTERNS):
        return Sensitivity.PRIVATE, SensitivitySource.RULE
    if any(pattern.search(text) for pattern in _INTERNAL_PATTERNS):
        return Sensitivity.INTERNAL, SensitivitySource.RULE
    # 教学意图本身带授权：对方明确要她记住的东西，按"可以随便说"处理。
    # 这条只在没命中任何敏感模式时生效，所以"记住我工资八千"仍然会被上面的规则拦住。
    if kind in (KnowledgeKind.SETTING, KnowledgeKind.QUOTE):
        return Sensitivity.PUBLIC, SensitivitySource.RULE
    # `fact` / `definition` 是"记住这个：X"，X 是什么我们一无所知，按"拿不准"处理。
    return Sensitivity.INTERNAL, SensitivitySource.RULE


def decide_lock(sensitivity: Sensitivity, consent: Consent) -> tuple[LockState, Consent]:
    """敏感度 → 锁。**失败方向必须选"问一句"或"不说"**，不是"先说了再说"。"""
    if sensitivity is Sensitivity.SECRET:
        return LockState.LOCKED, Consent.DENIED
    if sensitivity is Sensitivity.PRIVATE:
        if consent is Consent.GRANTED:
            return LockState.OPEN, Consent.GRANTED
        return LockState.LOCKED, Consent.DENIED
    if sensitivity is Sensitivity.INTERNAL:
        if consent is Consent.GRANTED:
            return LockState.OPEN, Consent.GRANTED
        if consent is Consent.DENIED:
            return LockState.LOCKED, Consent.DENIED
        return LockState.CONFIRM, Consent.PENDING
    return LockState.OPEN, Consent.GRANTED


@dataclass(frozen=True, slots=True)
class Visibility:
    """一条知识在当前语境下能不能用。``ask`` 为真表示"要用就得先问一句"。"""

    usable: bool
    ask: bool = False


_NEVER = Visibility(usable=False)
_OK = Visibility(usable=True)


def visible(
    entry: KnowledgeEntry,
    *,
    direct: bool,
    same_conversation: bool,
    asker_is_teacher: bool,
) -> Visibility:
    """分寸的读侧。**群聊里永远不读"涉及第三方隐私"的东西**，即便当事人在场。

    三档的实际含义：
    * ``open``：任何会话都能用；
    * ``confirm``：教它的那个会话里直接用；换了会话，先用一次问一句；
    * ``locked``：只在**教她的人的私聊**里可用。群里一律不注入——群里说话的不止一个人，
      "当事人也在场所以我可以说"这个推理在真实群聊里会翻车。
    """
    if entry.lock_state is LockState.OPEN:
        return _OK
    if entry.lock_state is LockState.LOCKED:
        return _OK if (direct and asker_is_teacher) else _NEVER
    if same_conversation:
        return _OK
    if entry.consent is Consent.GRANTED:
        return _OK
    if entry.consent is Consent.DENIED:
        return _NEVER
    return Visibility(usable=False, ask=True)


def visible_for_audience(
    entry: KnowledgeEntry,
    *,
    direct: bool,
    conversation_id: str,
    requester: str,
    now: datetime,
    require_specific_grants: bool,
) -> Visibility:
    owner = entry.taught_by == requester
    same_conversation = entry.source_conversation_id == conversation_id
    if not require_specific_grants or same_conversation:
        return visible(
            entry, direct=direct, same_conversation=same_conversation, asker_is_teacher=owner
        )
    if (
        entry.lock_state is not LockState.LOCKED
        and entry.sensitivity
        in {
            Sensitivity.PUBLIC,
            Sensitivity.INTERNAL,
        }
        and any(
            scope == conversation_id and now < expires_at
            for scope, expires_at in entry.audience_grants
        )
    ):
        return _OK
    return _NEVER


# ── 渲染 ─────────────────────────────────────────────────────────────────────


def render_knowledge(entries: list[KnowledgeEntry] | tuple[KnowledgeEntry, ...]) -> str:
    """把记忆拼成 Prompt 的一段。

    **不许出现"记忆/上下文/存档/数据库"这些词**：上一版 prompt 里加了
    `_WITNESS_RULE` 之后，她开始在 8/97 条回复里解释自己的记忆机制
    （"我只有上下文""没原话没时间戳"）。人不会这么说话，规则也不该给她这个话头。

    背诵类必须写成**正向约束 + 明确堵住退路**。2026-11-17 21:44 实测：原文就在
    Prompt 里（库里有 67 字四行），她还是回「背不全，就记住头一句…剩下几行一考就露馅」
    ——因为上一版只写了"记不清就直说"，等于给她留了最省事的那条路，
    而她的对话历史里正好有一句"我背不全"可以照抄。
    """
    if not entries:
        return ""
    lines = ["## 你记得的事"]
    for entry in entries:
        if entry.verbatim:
            quoted = entry.body.strip().replace("\n", "\n  ")
            lines.append(
                f"- 「{entry.topic}」的原文就在下面，**整段照抄**：\n"
                f"  {quoted}\n"
                "  要你背的时候，把上面这几行**全部念完**（有几行念几行），标点照抄，"
                "念完就停，不要解释、不要添自己的话。\n"
                "  对方说「来一段」「说句 X 语录」时，**就用上面这段原话**——"
                "不要自己另写一句新的。\n"
                "  **不许只说头一句**，也**不许说「记不全」「背不会」「只记得开头」**"
                "——原文就在你手上，照着念就行。"
            )
        elif entry.kind is KnowledgeKind.RULE:
            lines.append(f"- 有条规矩：{entry.body}。照这个来。")
        elif entry.kind is KnowledgeKind.PROMISE:
            lines.append(f"- 你答应过：{entry.body}。")
        else:
            lines.append(f"- 关于「{entry.topic}」：{entry.body}")
    return "\n".join(lines)


def verbatim_answer(entry: KnowledgeEntry) -> str:
    """背诵类问题的**确定性**答案：正文原样返回，模型只负责包一句人话。

    这不是省一次模型调用，而是把"她会不会编"这件事从概率问题变成不可能事件。
    """
    if not entry.verbatim:
        raise InvalidValueError("这条不是背诵类知识", kind=entry.kind.value)
    return entry.body


def require_body(body: str) -> str:
    text = (body or "").strip()
    if not text:
        raise InvalidValueError("正文为空")
    if len(text) > 4000:
        raise InvalidValueError("正文过长", length=len(text))
    return text


#: 已知游戏名。scope 归一化用它们做锚点；新游戏不在这里也能过
#: ——那种情况下不做映射（宁可不记，也不瞎归）。
_KNOWN_GAMES = (
    "永劫无间",
    "英雄联盟",
    "原神",
    "王者荣耀",
    "和平精英",
    "绝地求生",
    "三角洲行动",
    "崩坏",
    "幻兽世界",
    "永劫",
    "lol",
)


@dataclass(frozen=True, slots=True)
class FactIntent:
    """一句教学话能落成的事务事实。

    存在的意义："需要你记住我永劫无间的段位" + "我是高贵的龙王大人"
    这两条合起来才是一条完整事实（人 → game_rank → 永劫无间 → 龙王）。
    单独看任一条都不成立，这正是 2026-11-17 14:12 那段丢失的原因。
    """

    predicate: str
    scope: str
    value: str


#: 指令里出现这些词，就知道要记的是哪一类事实。顺序即优先级。
_FACT_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("段位", "什么实力", "什么水平", "排名", "rank"), "game_rank"),
    (("招式", "连招", "会什么", "技巧", "操作"), "game_skill"),
    (("叫什么", "id", "昵称", "游戏名", "账号"), "game_identity"),
    (("玩不玩", "爱玩", "玩的游戏"), "game_preference"),
)

#: 要从主句里剥掉的前缀（"我是高贵的龙王大人" → "龙王大人"）。
_VALUE_PREFIXES = ("我是", "我叫", "我的", "我会", "我玩", "我在", "我目前是")
_VALUE_SUFFIXES = ("段位", "实力", "水平", "了", "啊", "哈")


def teaching_fact(instruction: str, body: str) -> FactIntent | None:
    """从（指令，正文）对里得出一条事务事实。拿不准就返回 ``None``。

    刻意只认"指令里明确说了哪个游戏 + 要记哪一类"。不认就不记：猜错一个游戏名
    比不记更糟——真机上已经因为拼错字把"榴莲"变成了"刘炼"。
    """
    hint_text = (instruction or "").lower()
    game = next((name for name in _KNOWN_GAMES if name.lower() in hint_text), "")
    if not game:
        return None
    predicate = next(
        (kind for words, kind in _FACT_HINTS if any(word in hint_text for word in words)), ""
    )
    if not predicate:
        return None
    value = (body or "").strip().splitlines()[0].strip() if (body or "").strip() else ""
    for prefix in _VALUE_PREFIXES:
        if value.startswith(prefix):
            value = value[len(prefix) :].strip()
            break
    for suffix in _VALUE_SUFFIXES:
        if value.endswith(suffix):
            value = value[: -len(suffix)].strip()
            break
    if len(value) < 1 or len(value) > 40:
        return None
    return FactIntent(predicate=predicate, scope=game, value=value)
