"""Source-backed events; disclosure and forgetting are independent of retrieval."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from nexus.shared.domain.errors import InvalidValueError


class EpisodeCategory(StrEnum):
    MEAL = "meal"
    LEISURE = "leisure"
    SIGNIFICANT = "significant"
    OTHER = "other"


class EpisodeVisibility(StrEnum):
    PUBLIC = "public"
    PRIVATE = "private"


SECRET_PATTERN = re.compile(r"别告诉|不要告诉|不许告诉|别说出去|不要说出去|保密|秘密|私下")
_SENSITIVE = re.compile(
    r"病|药|医院|诊断|怀孕|流产|性|情人|出轨|恋爱|分手|离婚|工资|薪|债|借钱|账户|"
    r"密码|手机|电话|身份证|住址|地址|门牌|酒店|宾馆|定位|公司|客户|领导|辞职|裁员|"
    r"宗教|政治|党|信仰|抑郁|自杀|[0-9０-９]{6,}|@|wxid_|https?://|[\"“”「」]"
    r"|过敏|钱|红包|银行卡|股票|房|症|检查|痛|疼|约会|见面|出门|城市|姓名"
    r"|已隐去"
)
_THIRD_PERSON = re.compile(r"他|她|别人|同事|朋友|老板|孩子|老婆|老公|对象|爸|妈")
_PUBLIC_ACTIVITY = {
    EpisodeCategory.MEAL: re.compile(r"吃|喝|早餐|午餐|晚餐|早饭|午饭|晚饭"),
    EpisodeCategory.LEISURE: re.compile(r"看电影|看剧|打游戏|玩游戏|读书|看书|听歌|跑步|散步"),
}


def public_candidate(category: EpisodeCategory, body: str) -> bool:
    pattern = _PUBLIC_ACTIVITY.get(category)
    return (
        pattern is not None
        and bool(pattern.search(body))
        and not SECRET_PATTERN.search(body)
        and not _SENSITIVE.search(body)
        and not _THIRD_PERSON.search(body)
    )


@dataclass(frozen=True, kw_only=True)
class Episode:
    episode_id: str
    tenant_id: str
    channel_type: str
    channel_instance_id: str
    subject_identity_id: str
    subject_channel_user_id: str
    conversation_id: str
    source_message_id: str
    context_message_id: str | None
    category: EpisodeCategory
    quote: str
    context_quote: str
    event_date: date
    occurred_at: datetime
    last_confirmed_at: datetime
    confirmations: int
    visibility: EpisodeVisibility

    def __post_init__(self) -> None:
        if (
            not self.quote.strip()
            or len(self.quote) > 300
            or len(self.context_quote) > 300
            or not 1 <= self.confirmations <= 8
            or self.occurred_at.tzinfo is None
            or self.last_confirmed_at.tzinfo is None
            or self.last_confirmed_at < self.occurred_at
        ):
            raise InvalidValueError("Invalid episode source, clock or reinforcement")

    @property
    def lifetime_days(self) -> int:
        return 120 if self.category is EpisodeCategory.SIGNIFICANT else 30

    @property
    def half_life_days(self) -> float:
        base = 14.0 if self.category is EpisodeCategory.SIGNIFICANT else 3.0
        return base * (1.0 + math.log2(self.confirmations))

    @property
    def text(self) -> str:
        context = f"；当时的问题：{self.context_quote}" if self.context_quote else ""
        return (
            f"主体={self.subject_channel_user_id}；事件日期={self.event_date.isoformat()}；"
            f"本人原话：{self.quote}{context}"
        )


def retention(episode: Episode, *, now: datetime) -> float:
    age = (now - episode.last_confirmed_at).total_seconds() / 86400
    if now < episode.last_confirmed_at or age >= episode.lifetime_days:
        return 0.0
    return math.exp2(-max(age, 0.0) / episode.half_life_days)


def disclosure(
    episode: Episode, *, requester: str, direct: bool, conversation_id: str, now: datetime
) -> bool:
    """一条情节能不能出现在**这一次**对话里（C2 / P5-R7 §3）。

    四条判定，顺序即优先级：

    1. 衰减到阈值以下的一律不可用（本就会过期）；
    2. **R1 群里不复述"别人在别处"说的话**——群里有第三方在场，把 A 群/私聊里
       第三方的事搬进来就是替别人做披露。当事人**自己**说过的、且已判为可公开的
       情节仍然可以（P5-R7 §3：私聊本人可召回、群里本人可召回）；
    3. **R3 PRIVATE 只见本人**（私聊，且 requester 就是当事人）；
    4. **R2 私聊里提第三方只到"日常"这一档**——吃饭、休闲可以说，健康状况、
       财务、关系、位置这些即便是 PUBLIC 也不给，因为你没有替第三方授权。

    这是纯函数：``now`` 显式传入，不读时钟、不查库——灰度对比与故障回放的前提。
    """
    if retention(episode, now=now) < 0.05:
        return False
    about_requester = requester == episode.subject_channel_user_id
    if not direct:
        if episode.visibility is not EpisodeVisibility.PUBLIC:
            return False
        if about_requester:
            return True
        return episode.conversation_id == conversation_id
    if episode.visibility is EpisodeVisibility.PRIVATE:
        return about_requester
    if about_requester:
        return True
    return episode.category in (EpisodeCategory.MEAL, EpisodeCategory.LEISURE)


def lexical_relevance(query: str, episode: Episode) -> float:
    text = re.sub(r"\s+", "", query.casefold())
    body = (episode.quote + episode.context_quote).casefold()
    grams = {text[index : index + 2] for index in range(len(text) - 1)}
    overlap = sum(gram in body for gram in grams)
    category_match = (
        episode.category is EpisodeCategory.MEAL and bool(re.search(r"吃|餐|饭|喝", query))
    ) or (
        episode.category is EpisodeCategory.LEISURE
        and bool(re.search(r"电影|游戏|书|剧|歌|跑步|散步", query))
    )
    return max(0.7 if category_match else 0.0, min(overlap / 3.0, 1.0))
