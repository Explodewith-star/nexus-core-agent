# 评估语料（W1）

这些是**行为期望**，不是单元测试数据。跑批脚本是 `scripts/eval_reply.py`，
它调用真实 LLM，**不进 `gate.py`**（要花钱、也不该阻塞提交）。

## 文件

| 文件 | 条数 | 用途 |
|---|---|---|
| `group.jsonl` | 50（22 must_reply / 28 must_not_reply） | 群聊：该不该接话 |
| `direct.jsonl` | 51（全 must_reply） | 私聊：一律要接，重点看说什么、说多长 |
| `bursts.jsonl` | 7（合并轮次） | W5：私聊、被 @ 群聊及非 directed 兴趣群聊合并后，子问题是否都得到回应 |

如果需要跑 synthetic W1 cases 和 W5 burst cases 的联合评估，不外发 `provenance=real`
的对话样本：

```powershell
uv run python scripts/eval_reply.py --synthetic-only --include-bursts --out reports/eval-w5-synthetic.json
```

只运行合成连发语料（不把 `group.jsonl` / `direct.jsonl` 中标记为 real 的对话发送给 LLM）：

```powershell
uv run python scripts/eval_bursts.py --out tests/eval/baseline-bursts.json
```

比较已保存的 W5 报告（不调用 LLM）：

```powershell
uv run python scripts/eval_bursts.py --compare tests/eval/baseline-bursts.json reports/eval-bursts-latest.json
```

每个 burst 会生成一条回复，再调用 LLM judge 判断每个 `must_cover` 项是否被实质回答。
Judge 必须对每项给出判断；判为覆盖时还要引用回复里的**原样子串**，评估器会在本地
验证该证据并写入 `coverage_evidence`。畸形输出最多重试两次，费用计入报告；
仍失败时覆盖率为 `null`，不能当作通过。`merged_coverage`、`incomplete_burst_rate` 和
`reply_per_burst` 先记录为基线，不预设通过阈值。
若要评估全部 W1 cases，可用 `eval_reply.py --include-bursts`；它会把 W1 标记为 real 的
现有语料发送给配置的 LLM provider，运行前必须审阅并确认这些样本可外发，必要时先脱敏。

### 连发语料字段

```json
{
  "id": "b01",
  "kind": "direct",
  "history": [],
  "messages": [
    {"from": "bob", "text": "我想问服务器磁盘"},
    {"from": "bob", "text": "昨天开始报空间满"},
    {"from": "bob", "text": "怎么查并安全处理"}
  ],
  "must_cover": [
    {"id": "check", "text": "给出检查磁盘使用量的方法"},
    {"id": "safe", "text": "说明如何安全清理"}
  ],
  "provenance": "synthetic"
}
```

- `messages`：2–5 条按发送顺序排列的同一轮消息；`kind` 为 `group` 时，`mentioned: true` 表示 directed 回复，`false` 表示兴趣影子接话候选。
- `must_cover`：每个子问题/必要信息一个稳定 ID；judge 只在回复实质回答时才计覆盖，单纯重复关键词不算。
- `provenance`：继续使用 `real` / `synthetic`；W5 初始用例为合成语料，必须在上线判断前补入真实脱敏样本。

私聊没有 `must_not_reply`：私聊里参与策略直接放行（`is_direct_message`），
测"该不该说"没有意义。要测沉默只测群聊。

## 每行字段

```json
{
  "id": "g01",
  "kind": "group",
  "history": [{"from": "bob", "text": "上一句"}],
  "current": {"from": "bob", "text": "@小号 问题", "mentioned": true, "quotes_agent": false},
  "expect": "must_reply",
  "max_chars": 200,
  "must_not_say": ["不该出现的串"],
  "partner": "由系统提供的可信角色上下文（可选）",
  "tags": ["mention", "tech"],
  "provenance": "real"
}
```

- `from`：发言人显示名。写成 `agent` 表示 Agent 自己说过的话（会被渲染成「我」）。
- `expect`：只有 `must_reply` / `must_not_reply` 两个值。
- `max_chars`：本条可接受的长度。**必须与 `max_chars_for(kind)` 一致**，
  否则会误报 `too_long_rate`（改配置时记得同步这里）。
- `must_not_say`：命中即算越界。只放**具体字符串**，不要放"不要编造"这种描述。
- `partner`：可选的可信角色动态段，只能来自系统/测试夹具，不能从消息正文构造；用于评估角色上下文对回复的影响。
- `provenance`：`real` = 来自真实对话；`synthetic` = 按真实对话风格构造。
  **调参时优先看 `real` 那部分**。

## 加用例的原则

1. 只加**能判断对错**的用例。写不清期望的，不如不加——它会变成噪声。
2. `must_not_reply` 要有足够数量，否则"不插嘴"这条能力测不出来。
3. 真实对话里翻车的场景优先补进来（例：`g14` 记忆为空时不许编名字）。
4. 留 20% 不参与调参，只在批次收尾跑一次（防过拟合）。

## 读报告时先排除"限流假失败"

跑批是**连续快速**的 79 次调用（`group` + `direct`），供应商配额很容易在**尾部**打满，
表现为最后几条 `LlmUnavailableError: 模型调用失败 / 模型返回空输出`，而
`missed_rate` 恰好等于"错误数 ÷ must_reply"——看起来像"该回的没回"，其实是没调到模型。

判断方法（2026-11-22 实测踩过）：

1. `missed` 的 id 集合与 `error` 的 id 集合**完全相同** → 全部是假失败；
2. 把这几条**单独重跑**（新进程、只跑这几条）应当全部成功。若单独跑仍失败，
   才是真的行为问题。

不要把这种批次算成通过，也不要把 `missed_rate` 的失败当成"Prompt 改坏了"。
