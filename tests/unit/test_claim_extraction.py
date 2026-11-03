"""陈述抽取与证据绑定的单元测试。

这层的风险是**把 Agent 变成哑巴**：抽取过宽 → 每条回复都被判 unsupported →
拦掉 → 表现成"它突然不理人了"。所以测试重点和实现取舍一致：

* 抽取失败、输出不合协议、模型编造正文里不存在的陈述 → 一律**放行**；
* 模型编造池外引用 → 引用被丢弃，陈述降级；
* 只抽到观点/建议时 → 零 claims，门禁完全不介入。

另外单测 ``drop_claims``：整句删而不是字符串替换，否则会留下语法碎片。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from nexus.modules.conversation.application.claim_extraction import (
    ClaimExtractor,
    drop_claims,
)
from nexus.modules.conversation.application.ports import EvidenceItem
from nexus.modules.conversation.domain.output_policy import Claim, ClaimVerification
from nexus.shared.application.llm import (
    LlmCallError,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    LlmUsage,
)

POOL = (
    EvidenceItem(ref="msg:c1:10", text="我上个月搬到成都了"),
    EvidenceItem(ref="fact:fact_city", text="所在城市：成都"),
)


class StubLlm(LlmProvider):
    def __init__(self, payload: Any) -> None:
        self._payload = payload
        self.calls = 0
        self.last_request: LlmRequest | None = None

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.calls += 1
        self.last_request = request
        if isinstance(self._payload, Exception):
            raise self._payload
        body = self._payload if isinstance(self._payload, str) else json.dumps(self._payload)
        return LlmResponse(
            text=body,
            model=request.model,
            usage=LlmUsage(input_tokens=100, output_tokens=20),
            latency_ms=5,
        )


def payload(*claims: dict[str, Any]) -> dict[str, Any]:
    return {"claims": list(claims)}


async def extract(llm: LlmProvider, *, reply: str, evidence=POOL):  # type: ignore[no-untyped-def]
    return await ClaimExtractor(llm, model="stub").extract(reply_text=reply, evidence=evidence)


# ---------------------------------------------------------------- 不该拦


async def test_no_claims_means_gate_stays_out() -> None:
    """最常见的情况：整条回复都是建议和共情，没有需要核验的陈述。"""
    outcome = await extract(StubLlm(payload()), reply="先看 df -h，再决定要不要扩容。")

    assert outcome.claims == ()
    assert outcome.error is None


@pytest.mark.parametrize(
    "proposal",
    ["我可以叫你阿林吗？", "叫你小林可以吗？", "我想叫你小林，可以吗？"],
)
async def test_name_proposal_fragment_is_not_a_claim_about_existing_user_identity(
    proposal: str,
) -> None:
    text = "叫你" + ("阿林" if "阿林" in proposal else "小林")
    draft = proposal + "\n不过刚那事我还没消气，这称呼算我给你面子。"
    outcome = await extract(
        StubLlm(payload({"subject": "peer", "text": text, "refs": [], "supported": False})),
        reply=draft,
        evidence=(),
    )
    assert outcome.claims == ()


@pytest.mark.parametrize(
    "draft",
    [
        "你之前让我叫你阿林。",
        "我可以叫你阿林吗？\n你昨天让我叫你阿林。",
        "我可以叫你阿林吗？你住在成都。",
    ],
)
async def test_proposed_name_does_not_exempt_history_or_adjacent_user_facts(draft: str) -> None:
    text = "你住在成都" if "成都" in draft else "叫你阿林"
    outcome = await extract(
        StubLlm(payload({"subject": "peer", "text": text, "refs": [], "supported": False})),
        reply=draft,
        evidence=(),
    )
    assert len(outcome.claims) == 1
    assert outcome.claims[0].verification is ClaimVerification.UNSUPPORTED


@pytest.mark.parametrize(
    "text",
    [
        "本鲸鱼娘这是标准体型",
        "本小姐只是体积比较有安全感",
        "我的尾巴都竖起来了",
        "我尾巴被你拍到了",
    ],
)
async def test_new_whale_self_imagery_is_exempt_even_when_model_mislabels(text: str) -> None:
    outcome = await extract(
        StubLlm(payload({"subject": "peer", "text": text, "refs": [], "supported": False})),
        reply=text,
    )
    assert outcome.claims == ()


@pytest.mark.parametrize(
    "text",
    [
        "你昨天吃了番茄锅，本鲸鱼娘记得",
        "你说你的猫尾巴受伤了",
    ],
)
async def test_whale_reference_does_not_exempt_user_history(text: str) -> None:
    outcome = await extract(
        StubLlm(payload({"subject": "peer", "text": text, "refs": [], "supported": False})),
        reply=text,
    )
    assert len(outcome.claims) == 1
    assert outcome.claims[0].verification is ClaimVerification.UNSUPPORTED


async def test_llm_failure_does_not_block_anything() -> None:
    outcome = await extract(StubLlm(LlmCallError("boom", retryable=True)), reply="随便说点什么")

    assert outcome.claims == ()


async def test_unparsable_output_does_not_block_anything() -> None:
    """模型没按协议输出 → 退回"没有门禁"，而不是拦下整条回复。"""
    outcome = await extract(StubLlm("这不是 JSON"), reply="随便说点什么")

    assert outcome.claims == ()
    assert outcome.error == "unparsable"


async def test_claim_not_present_in_reply_is_discarded() -> None:
    """模型"编"了一条正文里没有的陈述。认了它就会凭空拦掉一条好回复。"""
    outcome = await extract(
        StubLlm(payload({"text": "Redis 7.2 引入了这个参数", "refs": [], "supported": False})),
        reply="先看 df -h。",
    )

    assert outcome.claims == ()


async def test_too_short_fragment_is_discarded() -> None:
    outcome = await extract(
        StubLlm(payload({"text": "好", "refs": [], "supported": False})), reply="好"
    )

    assert outcome.claims == ()


# ------------------------------------------------------------ 绑定与降级


async def test_claim_with_pool_ref_is_supported() -> None:
    outcome = await extract(
        StubLlm(payload({"text": "你上个月搬到成都了", "refs": ["msg:c1:10"], "supported": True})),
        reply="你上个月搬到成都了吧，那边还习惯吗？",
    )

    claim = outcome.claims[0]
    assert claim.verification is ClaimVerification.SUPPORTED
    assert claim.evidence_refs == ("msg:c1:10",)
    assert outcome.supported == (claim,)


async def test_invented_ref_is_dropped_and_claim_downgraded() -> None:
    """模型编了一个池里没有的引用（假装查过）。必须降级并留痕。"""
    outcome = await extract(
        StubLlm(
            payload({"text": "你上个月搬到成都了", "refs": ["msg:fake:999"], "supported": True})
        ),
        reply="你上个月搬到成都了吧？",
    )

    claim = outcome.claims[0]
    assert claim.verification is ClaimVerification.UNSUPPORTED
    assert claim.evidence_refs == ()
    assert outcome.dropped_refs == ("msg:fake:999",)


async def test_supported_flag_without_refs_is_unsupported() -> None:
    """模型说"有依据"却给不出引用，等同于没有依据。"""
    outcome = await extract(
        StubLlm(payload({"text": "你上个月搬到成都了", "refs": [], "supported": True})),
        reply="你上个月搬到成都了吧？",
    )

    assert outcome.claims[0].verification is ClaimVerification.UNSUPPORTED


async def test_explicitly_unsupported_claim_is_kept_for_the_gate() -> None:
    """模型明确说"这条我没依据"——这才是要拦的情况。"""
    outcome = await extract(
        StubLlm(payload({"text": "Redis 7.4 默认开启了这个选项", "refs": [], "supported": False})),
        reply="Redis 7.4 默认开启了这个选项。",
    )

    assert outcome.claims[0].verification is ClaimVerification.UNSUPPORTED
    assert outcome.unsupported


async def test_mixed_refs_keep_only_pool_members() -> None:
    outcome = await extract(
        StubLlm(
            payload(
                {
                    "text": "你在成都",
                    "refs": ["fact:fact_city", "fact:ghost"],
                    "supported": True,
                }
            )
        ),
        reply="你在成都对吧。",
    )

    assert outcome.claims[0].evidence_refs == ("fact:fact_city",)
    assert outcome.dropped_refs == ("fact:ghost",)


async def test_usage_is_reported_back() -> None:
    """核验是真实调用，用量必须带出去——否则成本核算少算一趟。"""
    outcome = await extract(StubLlm(payload()), reply="随便说点什么")

    assert outcome.usage.input_tokens == 100
    assert outcome.usage.output_tokens == 20


async def test_claim_cap_is_enforced() -> None:
    many = [
        {"text": f"第{index}条具体陈述内容", "refs": [], "supported": False} for index in range(20)
    ]
    reply = "".join(f"第{index}条具体陈述内容。" for index in range(20))

    outcome = await extract(StubLlm({"claims": many}), reply=reply)

    assert len(outcome.claims) <= 8


async def test_prompt_lists_the_evidence_pool() -> None:
    """池必须真的进提示词，否则模型无从引用。"""
    llm = StubLlm(payload())
    await extract(llm, reply="随便说点什么")

    assert llm.last_request is not None
    system = llm.last_request.messages[0].content
    assert "msg:c1:10" in system
    assert "fact:fact_city" in system


async def test_empty_pool_is_stated_explicitly() -> None:
    llm = StubLlm(payload())
    await extract(llm, reply="随便说点什么", evidence=())

    assert llm.last_request is not None
    assert "没有可用证据" in llm.last_request.messages[0].content


async def test_self_subject_claim_is_ignored_even_without_support() -> None:
    """关于助手自己的陈述一律不认，哪怕抽取器说它「无据」。

    真机事故（2026-10-31 连续两次）：人设里"被叫肥鱼要纠正"，回复
    「是鲸鱼宝宝啦」被抽成无据陈述 → 按句删掉 → 私聊看着会纠正、群聊看着默认，
    极端情况整条删空变成不理人。提示词里已经写了排除项，但小模型抽风式误判
    （三次里两次），所以这一层必须是**代码兜底**。

    门禁保护的是**用户**的事实，不是助手怎么称呼自己。
    """
    llm = StubLlm(
        payload(
            {
                "subject": "self",
                "text": "是鲸鱼宝宝啦",
                "refs": [],
                "supported": False,
            }
        )
    )

    outcome = await extract(llm, reply="是鲸鱼宝宝啦")

    assert outcome.claims == (), "自我称呼不该进陈述列表"


async def test_peer_subject_claim_without_support_is_still_flagged() -> None:
    """兜底不能顺手把真该拦的也放过去。"""
    llm = StubLlm(
        payload(
            {
                "subject": "peer",
                "text": "你上个月搬到成都了",
                "refs": [],
                "supported": False,
            }
        )
    )

    outcome = await extract(llm, reply="你上个月搬到成都了吧")

    assert len(outcome.claims) == 1
    assert outcome.claims[0].verification is ClaimVerification.UNSUPPORTED


async def test_prompt_excludes_the_assistant_own_identity() -> None:
    """助手关于自己的说法必须被排除在抽取之外。

    真机事故（2026-10-31）：人设接入「鲸鱼宝宝」后，群聊里被叫「肥鱼」回
    「是鲸鱼宝宝啦」，抽取器把它判成"关于对方/本次对话的无据陈述"删掉，
    于是群里看起来"默认被叫肥鱼"、私聊看起来会纠正——**同一套人设，行为不一致**，
    实际是门禁在抽风（有时抽到有时抽不到）。极端情况下整条回复被删空 → no_reply。

    自我称呼是角色设定，本来就没有证据可查，永远会判成无据。这条断言守的是
    提示词里那句排除，**删了它这个人设的核心互动就没了**。
    """
    llm = StubLlm(payload())
    await extract(llm, reply="随便说点什么")

    assert llm.last_request is not None
    system = llm.last_request.messages[0].content
    assert "助手关于自己的说法" in system
    assert "鲸鱼宝宝" in system, "要把这个具体误判写成例子，否则模型还是会抽"


# ------------------------------------------------------------ 删除陈述


def _claim(text: str) -> Claim:
    return Claim(claim_id="c1", text=text, verification=ClaimVerification.UNSUPPORTED)


def test_drop_claims_removes_whole_sentences() -> None:
    """按句删，不做字符串替换——替换会留下语法碎片。"""
    text = "先看 df -h 确认磁盘。Redis 8 默认开启了 AOF。然后再决定扩容。"

    rebuilt, removed = drop_claims(text, [_claim("Redis 8 默认开启了 AOF")])

    assert "Redis 8" not in rebuilt
    assert "先看 df -h" in rebuilt
    assert "然后再决定扩容" in rebuilt
    assert removed == ("Redis 8 默认开启了 AOF。",)


def test_drop_claims_returns_empty_when_everything_removed() -> None:
    """整条都是不可信陈述时返回空串，由调用方决定不发——不能发半句残话。"""
    rebuilt, removed = drop_claims("Redis 8 默认开启了 AOF。", [_claim("Redis 8 默认开启了 AOF")])

    assert rebuilt == ""
    assert removed


def test_drop_claims_is_noop_when_nothing_matches() -> None:
    text = "先看 df -h。"
    rebuilt, removed = drop_claims(text, [_claim("完全不相干的一句话内容")])

    assert rebuilt == text
    assert removed == ()


def test_drop_claims_tolerates_whitespace_differences() -> None:
    """模型常把换行/全角空格重写，严格比较会让真实陈述删不掉。"""
    text = "第一句。Redis  8\n默认开启了 AOF。第三句。"

    rebuilt, removed = drop_claims(text, [_claim("Redis 8 默认开启了 AOF")])

    assert "Redis" not in rebuilt
    assert removed


def test_drop_claims_removes_only_the_offending_line_of_a_multi_part_draft() -> None:
    """分条草稿里删一句不能连带删掉整条。

    真机事故（2026-10-31）：人设要求"不要每句都打句号"，草稿于是变成两行无标点的
    短句。旧实现只按句号切句，两行被当成一整句，删掉"你都问第几遍了"连
    "是鲸鱼宝宝啦"一起没了 → 整条 no_reply，用户看到的是"它又不理人"。
    """
    text = "是鲸鱼宝宝啦\n你都问第几遍了，还没问够啊"

    rebuilt, removed = drop_claims(text, [_claim("你都问第几遍了，还没问够啊")])

    assert rebuilt == "是鲸鱼宝宝啦", "只删掉出问题那一行"
    assert removed == ("你都问第几遍了，还没问够啊",)


def test_drop_claims_falls_back_to_sentences_for_cross_line_claims() -> None:
    """跨行的陈述按行匹配不到，必须退回按句删——否则会漏删。

    退回按句时**宁可多删**：一句话里既有无关内容又有不可信陈述，整句一起删。
    这是刻意的失败方向（漏删一条不可信陈述比多删一句话糟）。
    """
    text = "第一行放点别的\nRedis 8\n默认开启了 AOF\n第三行"

    rebuilt, removed = drop_claims(text, [_claim("Redis 8 默认开启了 AOF")])

    assert "Redis" not in rebuilt
    assert removed, "跨行陈述也必须删得掉"


@pytest.mark.parametrize("claims", [(), ()])
def test_drop_claims_without_targets_is_noop(claims: tuple[Claim, ...]) -> None:
    assert drop_claims("随便一段话。", claims) == ("随便一段话。", ())
