"""表情架的纯判断：一张表情的标签契约、四态流转、收藏评分。

**为什么这些逻辑在 domain 而不是 sql 里**：它们是"这张图能替代哪句话""这条标签
合格不合格""这张值不值得收藏"的判断，与库无关、与时钟无关（时间一律由调用方
传入），所以可以逐条回放——表情选错了要能复现，不能只靠翻日志。

打标口径来自两条外部结论（详见《图片标签识别与发送V2.0升级》§2）：

* 一张表情真正的信息是**它能替代的那几句人话**（AAAI 2019 的做法），
  而不是"一种情绪词"。4 个字的形容词在 7 张目录里能用，在 30 张里毫无区分度。
* 动图要看**整段动作**，所以标签由多帧拼图产出；``scene``（什么时候用）
  比情绪词更接近人的判断，但它是副字段——``substitutes`` 才是主字段。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from nexus.shared.domain.errors import InvalidValueError


class StickerState(StrEnum):
    """表情在架子上的四态。

    ``shadow``（只观察，不碰面板）→ ``pending``（想收）→ ``favorited``（已在面板）
    → ``disabled``（停用，不再进候选）。**只有 FAVORITED 能被发出去**：
    "她能不能发"在这个枚举上只有一个事实来源。
    """

    SHADOW = "shadow"
    PENDING = "pending"
    FAVORITED = "favorited"
    DISABLED = "disabled"


class StickerSource(StrEnum):
    """这张是怎么来的。"""

    PANEL = "panel"
    """收藏夹里本来就有（启动时同步进来的）"""
    RECEIVED = "received"
    """别人发来的（她见过，但还没收）"""
    ADMIN_ORDER = "admin_order"
    """管理员明确要求收藏的——跳过评分与冷静期，可立即发送"""


class FavoriteReason(StrEnum):
    """**闭集**：为什么收它。自由文本进 ``score_parts``，不进这一列。

    理由码要能 ``GROUP BY``；混进模型写的一句话会让这张表既不能聚合也不能约束长度
    （``chat_actions.reason_code`` 踩过同一个坑）。
    """

    ADMIN_REQUEST = "admin_request"
    USER_PRAISE = "user_praise"
    REACTION_HIGH = "reaction_high"
    TASTE_MATCH = "taste_match"
    MANUAL = "manual"


#: ``sticker_like``（同一轮生成里顺带给的 0~3）→ 0~1。
#: 用"同一轮的反应"而不是事后单独评分：前者是她的当下感觉，后者是冷读，而且多花一次调用。
REACTION_SCALE: dict[int, float] = {0: 0.0, 1: 0.35, 2: 0.7, 3: 1.0}

#: 评分权重。调之前先看 ``score_parts`` 里是哪一维在给分。
SCORE_WEIGHTS: dict[str, float] = {
    "reaction": 0.45,
    "taste": 0.30,
    "novelty": 0.15,
    "social": 0.10,
}

#: 收藏阈值（先影子观察，分布稳了再定）。
FAVORITE_THRESHOLD = 0.6

#: 单句替代语的硬上限：表情替代的是**短句**（AAAI 那篇只用 ≤5 词的消息对训练）。
SUBSTITUTE_MAX_CHARS = 10
SUBSTITUTE_MIN_COUNT = 3
SUBSTITUTE_MAX_COUNT = 5
#: 标签里的其它短字段。
TAG_MAX_CHARS = 6
SCENE_MAX_CHARS = 30
ON_IMAGE_TEXT_MAX_CHARS = 80

#: 描述句的前缀。``substitutes`` 写成描述（"一个蓝发女孩在摊手"）会让检索全面跑偏：
#: 它匹配的是"画面里有什么"，而不是"我想说什么"。
_DESCRIPTION_PREFIXES = (
    "一个",
    "一位",
    "一只",
    "图中",
    "图中是",
    "画面",
    "画面里",
    "这张图",
    "图片里",
    "照片里",
    "穿着",
    "站着",
    "坐着",
    "躺着",
    "正在",
    "上面写",
    "写着",
)
_DESCRIPTION_PATTERNS = (
    re.compile(r"^(?:这|那)(?:是|张|个)?(?:一|位|只)"),
    # 「在盆里躺着」「正在摊手」：位置词 + 持续体动词，是描述画面的典型形状。
    re.compile(r"(?:正在|在)[^，。！？]{0,5}(?:躺|坐|站|摊|趴|举|拿|挂|写|比|看|笑|哭)着?"),
    # 「图中/画面里」出现在任何位置都算描述（"猫在画面里"这种）。
    re.compile(r"(?:图中|画面里|图片里|照片里|屏幕上)"),
)


def looks_like_description(sentence: str) -> bool:
    """这句是不是在**描述画面**，而不是"一张图能替代的人话"。"""
    body = sentence.strip()
    if not body:
        return True
    if body.startswith(_DESCRIPTION_PREFIXES):
        return True
    return any(pattern.search(body) for pattern in _DESCRIPTION_PATTERNS)


@dataclass(frozen=True, kw_only=True)
class StickerLabel:
    """一张表情的结构化标签。

    ``substitutes`` 是主字段：这张图能替代哪几句人话。选图的正确顺序是
    "先想清楚这一轮我想说什么，再找能替代它的一张"，而不是"在情绪词里挑一个眼熟的"。
    """

    substitutes: tuple[str, ...]
    scene: str
    emotion: tuple[str, ...] = ()
    action: tuple[str, ...] = ()
    subject: tuple[str, ...] = ()
    on_image_text: str = ""
    valence: float | None = None
    arousal: float | None = None
    dominance: float | None = None

    @property
    def embedding_text(self) -> str:
        """写进向量库的文本。

        顺序有讲究：``substitutes`` 在最前（它是主字段），``scene`` 次之，
        情绪词与图上文字补充语境。图上的字往往是这张图真正的梗所在。
        """
        parts = ["／".join(self.substitutes)]
        if self.scene:
            parts.append(self.scene)
        if self.emotion:
            parts.append("／".join(self.emotion))
        if self.on_image_text:
            parts.append(f"图上的字：{self.on_image_text}")
        return "。".join(item for item in parts if item)

    def prompt_line(self, *, md5: str) -> str:
        """给模型看的一行候选。

        **只给它能判断的东西**：能替代哪几句人话、什么时候用、图上写了什么。
        完整的 md5 是噪音，取前 8 位（同一份目录里不会撞）。
        """
        bits = [f"能替代：{'／'.join(self.substitutes)}"]
        if self.scene:
            bits.append(f"场景：{self.scene}")
        if self.on_image_text:
            bits.append(f"图上字：{self.on_image_text}")
        return f"{md5[:8]} | " + " | ".join(bits)

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "substitutes": list(self.substitutes),
            "scene": self.scene,
            "emotion": list(self.emotion),
            "action": list(self.action),
            "subject": list(self.subject),
            "on_image_text": self.on_image_text,
        }
        if self.valence is not None:
            payload["vad"] = {
                "valence": self.valence,
                "arousal": self.arousal,
                "dominance": self.dominance,
            }
        return payload


def _text_list(payload: Mapping[str, Any], key: str) -> tuple[str, ...]:
    raw = payload.get(key)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return ()
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _vad(payload: Mapping[str, Any]) -> tuple[float | None, float | None, float | None]:
    raw = payload.get("vad")
    if not isinstance(raw, Mapping):
        return None, None, None
    values: list[float | None] = []
    for key in ("valence", "arousal", "dominance"):
        value = raw.get(key)
        try:
            number = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            values.append(None)
            continue
        values.append(max(-1.0, min(1.0, number)))
    return values[0], values[1], values[2]


def parse_label(payload: Mapping[str, Any]) -> StickerLabel:
    """把打标产出的 JSON 变成 ``StickerLabel``，并做**硬校验**。

    校验不过就抛 ``InvalidValueError``——这条图宁可不进目录，也不能带着
    "一个蓝发女孩在摊手"这种描述句进去：它会让检索全面跑偏，而且很难查
    （表现为"她挑的图总是差一点"）。
    """
    substitutes = _text_list(payload, "substitutes")
    if not substitutes:
        raise InvalidValueError("表情标签缺少 substitutes")
    if len(substitutes) < SUBSTITUTE_MIN_COUNT:
        raise InvalidValueError("表情标签的 substitutes 太少", count=len(substitutes))
    for sentence in substitutes[:SUBSTITUTE_MAX_COUNT]:
        if len(sentence) > SUBSTITUTE_MAX_CHARS:
            raise InvalidValueError("表情标签的替代语过长", value=sentence)
        if looks_like_description(sentence):
            raise InvalidValueError("表情标签的替代语写成了画面描述", value=sentence)
    scene = str(payload.get("scene") or "").strip()
    if not scene:
        raise InvalidValueError("表情标签缺少 scene")
    if len(scene) > SCENE_MAX_CHARS:
        scene = scene[:SCENE_MAX_CHARS]
    for key in ("emotion", "action", "subject"):
        for item in _text_list(payload, key):
            if len(item) > TAG_MAX_CHARS:
                raise InvalidValueError("表情标签的短字段过长", key=key, value=item)
    on_image_text = str(payload.get("on_image_text") or "").strip()[:ON_IMAGE_TEXT_MAX_CHARS]
    valence, arousal, dominance = _vad(payload)
    return StickerLabel(
        substitutes=substitutes[:SUBSTITUTE_MAX_COUNT],
        scene=scene,
        emotion=_text_list(payload, "emotion"),
        action=_text_list(payload, "action"),
        subject=_text_list(payload, "subject"),
        on_image_text=on_image_text,
        valence=valence,
        arousal=arousal,
        dominance=dominance,
    )


@dataclass(frozen=True, kw_only=True)
class StickerRecord:
    """架子上的一个条目（读侧视图）。"""

    md5: str
    state: StickerState
    source_kind: StickerSource
    labels: StickerLabel | None
    score: float = 0.0
    reason_code: FavoriteReason = FavoriteReason.MANUAL
    use_count: int = 0
    cool_until: Any = None
    """冷静期；``None`` 表示现在就能用。类型是 ``datetime``，这里放宽是为了不引时钟。"""


@dataclass(frozen=True, kw_only=True)
class StickerHit:
    """检索回来的一张候选。"""

    md5: str
    labels: StickerLabel
    similarity: float
    score: float = 0.0
    reason_code: FavoriteReason = FavoriteReason.MANUAL
    metadata: dict[str, Any] = field(default_factory=dict)


def score_sticker(
    *,
    reaction: float,
    taste: float,
    novelty: float,
    social: float,
    weights: Mapping[str, float] | None = None,
) -> tuple[float, dict[str, float]]:
    """收藏评分（0~1）＋ 四维明细。

    返回明细而不是只返回总分：调阈值之前必须先看清"是 reaction 在给分还是
    taste 在给分"，否则改了半天不知道动的是哪一维。
    """
    parts = {
        "reaction": max(0.0, min(1.0, reaction)),
        "taste": max(0.0, min(1.0, taste)),
        "novelty": max(0.0, min(1.0, novelty)),
        "social": max(0.0, min(1.0, social)),
    }
    active = weights or SCORE_WEIGHTS
    total = sum(parts[key] * active.get(key, 0.0) for key in parts)
    return round(max(0.0, min(1.0, total)), 3), parts


def reaction_from_like(value: int) -> float:
    """``sticker_like``（0~3）→ 0~1。越界按最近的一端处理。"""
    return REACTION_SCALE.get(max(0, min(3, int(value))), 0.0)


def same_scene_family(left: str, right: str, *, min_prefix: int = 4) -> bool:
    """两个 ``scene`` 是不是同一族（粗聚类）。

    判据是**最长公共前缀 ≥4 个字**，不做模型调用也不做分词：
    目的是"别一次给出 8 张几乎一样的"，粗到能分开"被指责但不想认真回"与
    "真的很委屈想哭"就够了。分得太细只是去冗余变弱，不会造成错误。
    """
    if not left or not right:
        return False
    common = 0
    for a, b in zip(left, right, strict=False):
        if a != b:
            break
        common += 1
    return common >= min(min_prefix, len(left), len(right))
