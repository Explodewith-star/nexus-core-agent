# 全渠道智能会话 Agent 平台 — W5「读完整再回」消息聚合开发清单

> 本文档是 W5 批次的**唯一任务来源**。风控红线沿用
> 《微信聊天功能开发清单_W1-W4》§12，时延账沿用其 §5.5，此处不重复。
>
> 文档状态：**阶段 0-2 已实现；群聊兴趣连发使用独立批次路径；阶段 3 评估器和 synthetic 基线已建立，真实脱敏语料待补**。
> 阶段 3 会额外调用 LLM judge，运行前应确认 API 费用。参数：**静默窗 6s / 硬上限 20s /
> 单批 5 条**（用户确认；以 §5.2 和实现为准）。

---

## 0. 一页结论

**问题**：worker 一次只处理一条消息（`item = pending[0]`），所以对方连发 6 句，
它就连回 6 条。在群里表现为「连着答采访」，在私聊表现为「你问了三件事它只答最后一件」。

**做法**：把「一批连续消息」当成**一个轮次**来处理 —— 等这个会话安静下来，重查一次
待处理队列，把这一批合并成**一次**生成、**一条**回复。

**这不是"少发几条"，而是产品卖点**：模型必须先看完对方说的全部内容再开口。
竞品比的是"能不能等"，我们能量出"读懂没读懂"（阶段 3 的两个新指标）。

**关键约束**：静默窗**不额外增加延迟**——它被吸收进已有的 `think_delay`（2~8s）。
单条消息的耗时与现在完全一致。

---

## 1. 问题与真实数据

2026-10-31 真机连测，用户在私聊连发 4 句，只收到 1 条有效回复。当时的两个直接原因
（全屏跳过 ACK 掉回复、配额一小时 3 句）已修复，见《开发进度追踪》§9.2m。
但即使这两个都修好，架构上仍然是**一条消息一条回复**：

```python
# auto_reply.py::run_once
# 一次只处理最早的一条：并发决定会让多条回复同时涌向 channel，
# 那正是风控最敏感的模式。
item = pending[0]
```

注释说的风险是真实的（并发决定 → 多条同时涌向通道），但它把解法选成了"逐条串行回复"，
于是变成了另一种同样显眼的模式：**稳定地一问一答，节奏完全由对方控制**。

群聊里更明显：被连续 @ 三次，就是三条独立回复，每条都受 rhythm 排队，
中间没有任何"我刚读完你们说的这些"的迹象。

---

## 2. 调研：别人怎么做

### 2.1 五个生产级来源

| 来源 | 机制 | 关键参数 / 细节 |
|---|---|---|
| [OpenClaw](https://docs.openclaw.ai/concepts/messages)（多通道 agent gateway） | dedupe + debounce，作用域 **channel + conversation** | 默认 **2000ms**；discord/slack 1500；whatsapp **5000**；telegram **300ms**。附件类立即 flush；控制指令绕过窗口；批的 ID/threading 取**最新**那条消息 |
| [Chatwoot Captain](https://github.com/chatwoot/chatwoot/issues/15430)（AI 客服） | 延迟 job + **执行时发现更新的消息就跳过**，让最新 job 干活 | 现状 0（issue 本身就在报"客户分几条发，AI 答第 1 条时问已经给过的信息"）。附件已有 `1s + min(n,4)s ≤ 5s` |
| [n8n message-debounce](https://github.com/uaiautomacao/n8n-nodes-message-debounce) | Redis + **Lua 原子脚本**防重复触发 | `Max Messages`、**`Max Wait Time`**、`Flush Keywords`、`First Message Behavior`、`Session TTL` |
| [AstrBot combine-messages](https://github.com/FreeDivers/astrbot_plugin_combine-messages) | 定时缓冲池合并连发（文本/图片/文件） | **指令类消息不参与合并** |
| 语音 agent endpointing（[AssemblyAI](https://www.assemblyai.com/blog/turn-detection-endpointing-voice-agent) / [Deepgram](https://deepgram.com/learn/turn-detection-voice-agents-silence-vad-semantic-models) / [LiveKit](https://docs.livekit.io/agents/logic/turns/tuning/)） | VAD + 静默阈值 + adaptive + **max wait** | 静默 **0.5–0.8s**；max wait ~3s；进阶是**语义端点检测**（看内容判断说完没有） |

Chatwoot 那个 issue 跟我们的 bug 几乎逐字相同：

> On WhatsApp, customers commonly split a single request across several short messages…
> Captain enqueues one `ResponseBuilderJob` per incoming message, with no delay, so it
> starts answering the first message before the second one arrives. The customer then
> gets a reply asking for information they had already sent.

### 2.2 六条被独立验证过的规则

1. **窗口按「会话」计**，不是全局（全部来源一致）
2. **静默窗口必须配硬上限（maxWait）**——否则一个话痨能让它永不回复。
   n8n 与语音 endpointing 都单独强调
3. **媒体 / 附件立即 flush**，别让"发张图"陪等
4. **指令 / 紧急词绕过窗口**（OpenClaw control commands、n8n Flush Keywords、AstrBot 指令不合并）
5. **最大条数上限**
6. **原子性**——同一批不能被处理两次（n8n 用 Redis Lua）

### 2.3 两个值得单独记住的设计

**「过期 job 跳过」（Chatwoot）**：每条消息入队时带延迟，执行时若发现有更新的消息，
就放弃自己、让最新的 job 干活。因为历史是**执行时**重建的，延迟的 job 天然能看到后到的消息。
这比维护一个显式 batch 对象改动小。

**「语义端点检测」（语音界正在走的方向）**：不看静默时长，而是看**内容**判断说完没有
（「我想问的是……」没说完，「就这样吧」说完了）。IM 领域几乎没人做——这是阶段 4 的差异化，
但必须先有阶段 3 的语料，不能拍阈值。

---

## 3. 我们的现状差距（架构级）

| 现状 | 问题 |
|---|---|
| `auto_reply.py::run_once` 写死 `pending[0]` | 一条消息一次生成一条回复 |
| `NEXUS_SEND_MERGE_WINDOW_SECONDS` 只存在于 W1-W4 文档 | 代码里不存在；且**当时填的 300 秒是错的**（= 等 5 分钟没人说话才回），说明没推演过语义 |
| `to_produce_command(pending)` 单条签名 | 传不进"一批消息" |
| `HistoryCursor.of(item)` 单条构造上界 | 合并后这几条会在「最近对话」里**重复出现一遍** |
| `chat_actions` 兼作"这条决策过没有"的标记 | 合并后**每一条都必须留痕**，漏一条就是反复重判、反复烧调用 |
| 配额数 `kind='reply'` 的行 | 合并 1 次若写 N 行 `reply`，配额虚增 N 倍 |

**我们有一个别人没有的优势**：`think_delay` 本来就在生成前等 2~8 秒。
**静默窗可以直接吸收进这个等待**，而 OpenClaw / n8n 是要在消息到达后**额外**加窗口的。
详见 §6。

---

## 4. 方案选型

**方案 A：Chatwoot 式「过期 job 跳过」**
改动小，但语义仍是「回最后一条，前面几条算历史」。模型没有被明确告知要覆盖整批，
遇到"我一共问了三件事"时容易只答最后一件。**这是"少发了几条"，不是"读懂了再回"。**

**方案 B：显式轮次（采用）**
等安静 → 重查该会话的待处理批次 → 构造 `PendingTurn` → Prompt 明确写
「对方刚才连续发了 N 条，一起回一条」→ 批尾写 `reply`、其余写 `merged`。

选 B，因为卖点在「先读懂再回」，而 A 的语义表达不出这一点。

**但吸收 A 的两个点**：批的身份 / 回复线程取**最新**那条消息（与 OpenClaw 一致）；
执行前重查（B 本来就要重查，天然具备）。

---

## 5. 设计

### 5.1 数据流

```text
find_pending（按 (occurred_at, channel_sequence, message_id) 排序）
  ↓ 取批首 head = pending[0]
think_delay（2~8s，原有；它同时就是静默窗的主体）
  ↓
等待静默（见 5.3；只在"批还没说完"时才真的多等，且不超过 max_wait）
  ↓
重查 find_pending → select_turn() 挑出这一批
  ↓
一次生成（signal.text = 整批渲染，带说话人标签）
  ↓
chat_actions：批尾 kind='reply'，其余 kind='merged' + reason_code='merged_into:<批尾>'
  ↓
outbox 'response.ready'（一条回复，仍可 ≤3 段）
```

### 5.2 参数（2026-10-31 真机实测后修定）

| 配置 | 值 | 说明 |
|---|---|---|
| `NEXUS_AUTO_REPLY_MERGE_QUIET_SECONDS` | **6.0** | 静默窗。**按实测节奏定**：对方连发三句的间隔是 3~6 秒，第一版取 1.5 秒只能合并相邻两条 |
| `NEXUS_AUTO_REPLY_MERGE_MAX_WAIT_SECONDS` | **20.0** | 硬上限。必须明显大于静默窗，否则窗口还没走完就被掐断 |
| `NEXUS_AUTO_REPLY_MERGE_MAX_MESSAGES` | **5** | 超过则取**最后** 5 条 |

生效参数同时由平台 `/health` 的 `message_merge` 暴露，排查时先看运行值，不凭 `.env` 或代码默认值猜。

**为什么是 6 秒而不是参考实现里的 2 秒**：OpenClaw 默认 2000ms 是给
"英文短句分两段发"的场景；WhatsApp 那档是 5000ms。我们面对的实测节奏是 3~6 秒
（中文输入法一句话打完再发，中间会有停顿），取 6 秒才盖得住。
第一版取 1.5 秒是**所有参考里最小的**，等于只合并了"手滑连发两条"。

### 5.3 等待逻辑（无条件去抖，2026-10-31 修正）

```text
1. think_delay 先等 2~8 秒（拟人思考）
2. 重查 → 看批尾年龄：
     tail_age >= quiet            → 立即生成
     tail_age <  quiet            → 再等 (quiet - tail_age)，且不超过剩余 max_wait
3. 最多重查 4 轮（有界，不做无界循环）
```

**第一版是错的，记在这里避免重复**：它只在"已经看到第二句"时才等，理由是
"单条消息零额外延迟"。真机结果是**半合并**——对方第一句进来时还是孤零零一条，
被单独回了；后面两条又各自成批。用户看到的是"有时候合并、有时候不合并"，
比完全不合并更难理解。

**宁可多等约 1 秒，也不要半合并。** 实测代价：`think_delay`（2~8 秒）会吸收
大部分等待，平均只多约 1 秒（推导：`E[max(0, 6 - (0.5 + U(2,8)))] ≈ 1.0`）。

### 5.4 六条边界规则（每条都有明确理由）

| # | 规则 | 理由 |
|---|---|---|
| 1 | 只合并**同一个会话** | 跨会话合并会让 A 群的上下文被用来回答 B 群 |
| 2 | 普通群聊批次仍**只合并 directed 消息**；兴趣接话走独立批次，限定同群、同发送者、非 directed | 不放宽普通回复边界，避免把别人之间的闲聊当成对 Agent 说的话 |
| 3 | 上限 5 条，超了取**最后** 5 条 | 刷 20 句时人也是回最后几句；更早的标记 `merged_overflow` 不丢审计 |
| 4 | 媒体默认立即flush；**开启图片理解时，图片与文字共同等待原有静默窗** | 避免图片先回、后发解释被拆成第二轮；其它媒体及关闭开关时保持原行为 |
| 5 | **短指令绕过窗口**：命中"整句就是一个短词"（确认/取消/停）时立即处理 | 会话内遗忘确认依赖这个判定，被合成就废了 |
| 6 | 一次只允许一个会话在生成 | 现有全局单飞已保证，合并后更要守住 |

**2026-11-01 实施补齐**：准入管理开启时，私聊扫描遇到管理命令或确认/取消短词就在其前截断，
不把命令合进普通聊天。当前批实际参与生成的每条消息以原 `msg:<message_id>` 加入证据池；
溢出消息不入池，历史游标仍用批首。消息引用仍须核验数据库中的会话归属。
必回路径若核验后整轮删光，最多重生成并再次核验一次；仍失败则发送确定性短提示，
保留一次决策的逐条审计，全部已返回的模型用量累加。非 directed 主动回复、显式陈述门禁、
敏感度拦截不因此放宽。

**2026-11-01 图片子项**：`NEXUS_VISION_ENABLED=true` 时图片不立即flush。
图片本体按原消息ID绑定，只解析保留在当前批中的图片；历史游标、逐条merged和overflow审计不变。
超过单轮图片上限不悄悄只看一部分，明确反馈。详见[图片理解 P3-R2](全渠道智能会话Agent平台_图片理解与文字接话_P3-R2.md)。

**兴趣接话批次（不改变普通 W5 群聊规则）**：仅在兴趣开关开启且偏好服务可用时，
对有文本的非 directed 群消息收集同一发送者的连续消息；相邻消息间隔不得超过静默窗。
换发送者、@ 别人或 Agent、媒体边界以及短指令都结束该批次。批次成型后逐条评分再取
最强偏好命中，不把整段文字压成一个 embedding 重心；只做一次参与决策和一次回复生成。
分组判定在应用层完成，`ParticipationPolicy` 仍只接收显式输入并保持纯函数。

### 5.5 账本语义（最容易翻车的地方）

| 行 | `kind` | `target_message_id` | `reason_code` |
|---|---|---|---|
| 批尾（真正发送的那条） | `reply` | 批尾 | 正常原因码 |
| 批次内其余消息 | `merged` | 各自的消息 ID | `merged_into:<批尾 ID>` |
| 超过上限被挤掉的 | `merged` | 各自的消息 ID | `merged_overflow` |

三条要求：

1. **每条都要有一行**。`find_pending` 的反连接是
   `NOT EXISTS (chat_actions WHERE target_message_id = ...)`，不看 `kind`——
   漏写任何一条都会被反复重判。
2. **配额只数 `kind='reply'`**（`SqlSendLedgerQuery` 已是如此），所以 `merged` 行不虚增。
   如果偷懒给 N 条都写 `reply`，合并 5 条会被记成消耗 5 次，配额等于白缩 5 倍。
3. **`kind` 是纯 Text 列、无 CHECK 约束**，加新值**不需要迁移**。

影子兴趣批次沿用同一账本：批尾写 `kind='no_reply'` /
`reason_code='interest_shadow'`，其余消息写 `kind='merged'`。整个批次不写 outbox、
不推进真实发送冷却；合并行不得被发送流水当作回复计数。

### 5.6 Prompt 侧

- `signal.text` = 整批渲染。私聊按行拼接；群聊每行带 `成员N：` 前缀，
  与 `render_history` **共用同一套 `_speaker_for()` 编号**（否则历史里是成员2、
  提问里是成员1，比不标更糟）。
- `HistoryCursor` 用**批首**构造：批次本身在 `signal.text` 里，不能再进「最近对话」，
  否则模型会看到同一句话两遍。
- 指令新增一条：**「对方刚才连续发了 N 条，请一起回一条，不要逐条回」**。
  按 W3 的经验，给模型的选项要写成**约束**；写成可能性它不会遵守。
- 批内若有人问了互不相关的问题，允许用分条（≤3 段）分别答，但**不发 N 条**。

---

## 6. 延迟代价（约 1 秒，实测）

原有时延账（W1-W4 文档 §5.5）：`think_delay` 2~8s 已经存在于生成之前。

| 情形 | 现在 | 合并后 |
|---|---|---|
| 单条消息（距批尾 >6s） | think_delay 2~8s | **完全不变** |
| 单条消息（刚发出，think_delay 抽到 2s） | 2.5s | 最多 6s（**+1s 平均**） |
| 连发 3 条（间隔 5s，批尾距今 0.2s） | 3 次 think_delay + 3 次生成 + 3 条发送 | 1 次 think_delay + 等安静 + 1 次生成 + 1 条发送 |
| 话痨连续发不停 | N 条消息 N 条回复 | max_wait 20s 到点回 1 条 |

**净效果：发送条数下降、模型调用次数下降、总延迟在连发场景下下降。**
单条消息平均多约 1 秒——这是"不再半合并"的代价，明确接受。

---

## 7. 分阶段实现与验收

### 阶段 0：文档（本文件）
- 修掉 W1-W4 文档里 300 秒的错误，指向本文档

### 阶段 1：核心聚合
- `PendingTurn`（批首/批尾/长度）+ `select_turn()` 纯函数
- worker 主循环：动 `pending[0]` 的取批逻辑、静默等待（有界）、重查
- 三个配置项 + 六条边界规则
- **验收（单测）**：
  - 单条消息不产生任何额外 sleep
  - 连发 3 条只调用 1 次生成
  - 群里遇到非 directed 就截断
  - 超过 5 条时取最后 5 条，且更早的记 `merged_overflow`
  - 批内有媒体消息时不再等待
  - 「确认」类短词不进聚合

### 阶段 2：账本与可观测
- `kind='merged'`、`reason_code` 两种新值
- `HistoryCursor` 用批首
- `AutoReplyTick` 暴露批次（`covered` / `merged`）
- **验收（集成）**：合并 3 条 → `chat_actions` 3 行（1 reply + 2 merged）、
  配额只算 1、`find_pending` 不再返回这 3 条

### 阶段 3：可度量（卖点落地）——评估器已实现，synthetic 基线已建立

- 连发语料位于 `tests/eval/corpus/bursts.jsonl`：一条完整需求拆成 2–5 条消息，并标注每个必答子问题。
- `b07` 增加了非 directed 群聊兴趣话题样本；worker 的合并次数由独立单测验证，覆盖 judge 只验证合并正文的回答完整度。
- 仅运行 synthetic burst（不把 W1 标记为 real 的对话发送给 LLM）：
  `uv run python scripts/eval_bursts.py --out tests/eval/baseline-bursts.json`
- 后续 synthetic 基线对比（不调用 LLM）：
  `uv run python scripts/eval_bursts.py --compare tests/eval/baseline-bursts.json reports/eval-bursts-latest.json`
- synthetic W1 + W5 联合评估可用
  `uv run python scripts/eval_reply.py --synthetic-only --include-bursts --out reports/eval-w5-synthetic.json`；
  只运行全部 W1 cases 时，`--include-bursts` 会连同标记为 real 的现有样本发给 provider，
  使用前必须先审阅/脱敏并确认可外发。
- 每个有回复的 burst 额外调用一次 LLM judge。
- `merged_coverage`：必须子问题中被 judge 判为实质回答的比例；若 judge 有错误，报告为 `null` 并暴露错误数，不伪造通过结果。
- Judge 对每个子问题都要返回 covered/missing 与证据；covered 项的证据必须是回复原文子串，评估器会本地校验并保存，便于人工抽查误判。
- `incomplete_burst_rate`：没有回复或至少漏答一个子问题的 burst 比例。
- `reply_per_burst`：每个输入 burst 实际发出的物理消息平均数；分条 parts 按多条计数。
- **2026-11-01 更新 synthetic 基线**（7 bursts / 19 个必答项）：`merged_coverage=0.7895`
  （15/19）、`incomplete_burst_rate=0.4286`（3/7）、`reply_per_burst=1.5714`，judge/generation
  错误均为 0，成本 4,497 微美元。新增的非 directed 群聊兴趣样本 `b07` 覆盖锅底建议；
  其余漏项为 `b03` 的连接池/泄漏下一步、`b05` 的日志识别与清理后验证、`b06` 的凭据保护或备份。
  证据与逐批结果见 `tests/eval/baseline-bursts.json`。
- 这些样本仍只是 **synthetic 可度量基线，不是验收通过或实群通过**；judge 错误为 0 不代表样本量足够。
  下一步补真实脱敏连发样本；迭代后要求 W1 `missed_rate` 不变差、judge 错误为 0、覆盖率提升，再基于足够样本定阈值。

### 阶段 4（可选，需先有阶段 3 数据）：语义端点检测
窗口内最后一条若以「我想问的是」「那个」「然后」等未完成信号结尾，或整批没有问句/陈述结束特征，
就再多等一轮；反之立即动手。**用真实语料验证收益 > 0 才上，不许拍阈值。**

---

## 7.1 实现与验证记录（2026-10-31）

**代码落点**

| 改动 | 位置 |
|---|---|
| `PendingTurn` / `select_turn()` / `render_turn()` | `conversation/application/auto_reply.py` |
| worker 取批：`_resolve_turn()` / `_pending_snapshot()` / `_select_turn()` | 同上，`run_once` 里 `pending[0]` → `turn.tail` |
| `speaker_labels()` / `speakers_label()`（与历史共用编号） | 同上 |
| `kind='merged'` / `merged_overflow` 两类审计行 | `produce_response.py::_record_merged` |
| `merged_message_ids` / `overflow_message_ids` / `batch_size` | `ProduceResponseCommand` → `ReplyPipelineCommand` → `GenerateReplyCommand` |
| 聚合指令（"把这 N 条当成一次请求，只回一条"） | `reply.py::_instruction` |

**三个实现中被真实链路纠正的点**（都不是设计时想到的）：

1. **`_pending_snapshot` 的条数必须是 `merge_max_messages × 2`**。一开始取
   `merge_max_messages`，结果超出上限的消息**根本看不见**，`merged_overflow` 永远
   写不出来——那几条就会在下一轮变成独立回复，绕回"答采访"。一倍留给这一批，
   一倍留给被挤掉的。
2. **`HistoryCursor` 必须用批首**。第一版用了批尾，于是同批消息先作为「最近对话」
   出现一遍，又在「本轮要求」里出现一遍。模型会把它当成对方在**重复强调**。
   这个 bug 不报错、不影响测试（单测的历史是独立的），只有真链路看 Prompt 才发现。
3. **`merge_quiet_seconds=0` 必须是"关闭聚合"的总开关**，而不是"不等待但仍合并"。
   否则运维想退回"一条一答"时得同时改两个参数，且既有集成测试全部变成合并语义。

**真机复测（2026-10-31 17:59）暴露的两个问题与修正**

用户连发 3 句（间隔 3~6 秒）后，收到的回复既**没有合并**也**自相矛盾**。

| 现象 | 根因 | 修正 |
|---|---|---|
| 09:57 的 277/278/279 三句只合并了前两条，279 单独回 | 静默窗 1.5 秒 < 实测间隔 6 秒；而且只在"已看到第二句"时才等 | 窗 1.5→**6.0**、上限 10→**20**、改为**无条件去抖**、轮数 3→4 |
| 「我不吃东西，没法陪你涮」+「番茄锅我完全能吃」同一轮自相矛盾；且「几点？」90 秒内问了两遍 | 私聊/群聊人设里**从来没写过"你是个什么样的人"**，模型只能按"我是语言模型"去填 | 新增 `_IDENTITY_RULE`（会吃饭、有自己的口味、别说自己是程序）+ `_CONSISTENCY_RULE`（不要自相矛盾、别重复问已经问过的） |

修正后同一场景真 LLM 复测（间隔 5 秒三连发）：

| 观测项 | 值 |
|---|---|
| 模型调用 | **1** |
| `chat_actions` | **3** 行（1 `reply` + 2 `merged`） |
| 投递回复 | **1** 条：`火锅，辣的。清汤那种没什么意思。` |

回复给出了自己的明确偏好，不再自称不吃东西，也不再重复提问。

**教训**：「拟人」不只是节奏和分条，**还包括有身体、有偏好、前后一致**。
只写"直接、简短、不说客套话"等于给了一个没有生活的人设，模型就会用
"我是助手我没有身体"来填补空白——这比任何机器指纹都更像机器。



输入（私聊连发 3 条）：

```text
我想问下服务器的事
就是那个磁盘
昨天开始一直提示满了，怎么处理比较好
```

结果：

| 观测项 | 值 |
|---|---|
| 一次 tick 覆盖消息 | `conv-w5:3`, `conv-w5:1`, `conv-w5:2` |
| 模型调用次数 | **1** |
| `chat_actions` 行数 | **3**（1 × `reply` + 2 × `merged:merged_into:conv-w5:3`） |
| 投递的回复条数 | **1**（分 3 段） |
| 配额消耗 | **1**（只有 `reply` 行计数） |

模型拿到的提问段（历史为空，批内 3 条只出现一次）：

```text
## 本轮要求
对方刚才连续发了 3 条消息，按时间顺序如下（最后一条消息ID conv-w5:3）：
我想问下服务器的事
就是那个磁盘
昨天开始一直提示满了，怎么处理比较好
**把这 3 条当成一次请求，只回一条**：不要逐条回，也不要把对方说过的话再复述一遍。
如果里面其实是几件互不相关的事，用 parts 分不超过 3 段分别答，但仍然是一次发送。
```

回复把三句话合成一个完整排查流程（`df -h` 定位 → 日志占用的处理 → logrotate 收口），
不是三段各自回答"服务器/磁盘/提示满"。

**测试增量**：单测 +10（含 `select_turn` 五条边界、批尾为零额外等待、媒体立即 flush、
群内多人标签、tick 覆盖范围、历史游标用批首）；集成 +3（3 行审计、合并后不再 pending、
溢出记 `merged_overflow`）。`gate.py --full` 8 步全绿：**583 unit+contract / 113 integration**，
通道包 128。

**阶段 3 实现记录**：新增
`scripts/eval_bursts.py` 与 `tests/eval/corpus/bursts.jsonl`，`eval_reply.py --include-bursts`
会把 `merged_coverage`、`incomplete_burst_rate`、`reply_per_burst` 写进同一份报告。
独立 synthetic 跑批已建基线。Judge 需对每项提供原文证据，评估器校验该证据确实是回复子串；
无效 JSON 有界重试两次，最终失败会显式记错并令覆盖率为 `null`。
当前样本小且为 synthetic，**不能据此宣称真实连发覆盖已达标**。


---

### 7.2 群聊兴趣连发

- `select_turn()` 的 directed-only 规则保持不变；非 directed 兴趣批次使用独立的
  `select_interest_burst()`，边界为同会话、同发送者、相邻间隔不超过静默窗。
- 同批偏好一次加载、逐条 embedding、按偏好取最高分，避免拼接文本导致主题稀释。
- 群活跃判断把当前批次所有消息计入活动量；配额、影子模式和逐条审计仍走现有链路。
- 运行配置曾与本文不一致：`Settings` 实际默认是 1.5s / 10s，而 `AutoReplyConfig` 和已确认方案是
  6s / 20s。现已统一默认值与 `.env.example` 为 6s / 20s / 5 条，并由 `/health.message_merge` 暴露实际值。
- 真实测试间隔 6.19s / 4.13s：首句与第二句按 6s 窗口分开；第二、三句应进入同一个兴趣候选批次。
- 真实测试使用普通 `start-nexus.bat`；本机 `.env` 设置 `NEXUS_INTEREST_SHADOW=false`，
  由既有通道白名单和 access policy 控制聊天范围，不增加专用模式或额外过滤器。当前 allowlist
  包含 fishTest 群和一个 direct 会话；兴趣主动接话只走群聊路径，direct 仍按普通自动回复工作。
- 改配置后先在微信关闭时停止平台/通道，再打开并登录微信后正常启动。测试结束后可将
  `NEXUS_INTEREST_SHADOW` 改回 `true` 并重启，恢复影子模式。
- 验收：同发送者两条非 directed 兴趣消息只生成一个 `interest_shadow` 候选；每条消息
  均有 `chat_actions`；没有 outbox。换发送者、@ 别人、directed 消息和超窗消息不得并入。

## 8. 风险登记

### 2026-11-02：普通群聊补充边界修订

普通群聊不再一律在第一条无@消息处截断：批首必须明确@／引用Agent，
之后仅可合并**同一发送者、相邻间隔不超过既有静默窗**的连续补充。
换人、@别人、引用别人和暂停／恢复控制句必须停止；不扩大独立兴趣批次的权限。
这修复“@她说一件事，6秒后补一句要求，补充被当主动消息丢弃”的路径。
合并仍用批首历史游标，每条都写审计，批尾reply、其余merged，溢出留痕不变。
后续消息若在生成后才到达，可使用回复决策账本恢复同人延续，不依赖Agent气泡已回采。
详细控制规则见[W1–W4 §16](全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md#16-群聊控制修订w3w52026-11-02)。

结构回归通过不代表模型逐问答全；最新连发覆盖和缺失子问保留在进度追踪，
不得改宽judge标准或只用“生成成功／merged行数”代替内容覆盖验收。

| 风险 | 触发条件 | 后果 | 缓解 | 残余 |
|---|---|---|---|---|
| 合并导致该回的不回 | `select_turn` 截断规则写错 | "我问了三件事它只答一件"，比慢更糟 | W5 阶段 3 `merged_coverage` 基线；`missed` 不得上升 | 中 |
| **半合并** | 静默窗小于对方真实打字间隔，或只对"已看到第二句"生效 | 用户看到"有时合并有时不合并"，比完全不合并更难理解 | 无条件去抖；窗口按实测节奏定（6s），不按直觉定 | 中 |
| **人设自相矛盾** | 人设里没有身份 / 一致性约束 | 「我不吃东西」+「番茄锅我能吃」；同一件事问两遍——**比机器指纹更像机器** | `_IDENTITY_RULE` + `_CONSISTENCY_RULE`，群聊私聊都加 | 中 |
| `chat_actions` 漏写 | 新增决策路径忘了写 | 同一批被反复重判、反复烧模型调用 | 集成测试断言行数；`merged` 行是硬需求 | 低 |
| 配额口径被污染 | 给 N 条都写 `reply` | 配额虚缩 N 倍，用户又遇到"只回一次" | 只批尾写 `reply`；测试断言配额只算 1 | 低 |
| 群里把闲聊并进回复 | 普通 W5 与兴趣批次边界混用 | 答非所问，社交尴尬 | 两套选择器分离；兴趣批次限同发送者且在 @ 他人/换人时截断 | 中 |
| 「确认」被合并 | 短指令没绕过 | 遗忘确认失效，用户觉得"它没听懂" | 规则 5 + 单测 | 低 |
| 单个会话卡住整个 worker | 静默等待写成无界循环 | 其他会话全部停摆 | 等待有界（最多 3 轮重查 + max_wait 10s）；单条消息直接不等 | 低 |
| 同批消息在 Prompt 里重复出现 | `HistoryCursor` 用批尾 | 模型以为对方在重复强调，答得莫名其妙 | 用**批首**构造游标（已修，真链路口径验证） | 低 |
| 溢出消息被静默丢弃 | 快照条数取 `merge_max_messages` | 超出上限的消息看不见，下轮各自成批，绕回答采访 | 快照取 `2 ×`；溢出写 `merged_overflow` | 低 |
| 遗忘请求夹在批中间 | 批尾不是遗忘请求 | 那条遗忘请求被并进普通回复，不会真的删 | 首尾各判一次；中间的漏判是**已知残余**，概率低（遗忘请求通常本身就是最后一句） | 中 |
| 长批导致 Prompt 过长 | 5 条 × 长消息 | 成本上升、模型抓不住重点 | 上限 5 条；`max_chars` 与 `max_output_tokens` 联动不变 | 低 |

---

## 9. 与其它文档的分工

- **本文档**：W5 的任务编号、设计约束、边界规则、验收门槛
- **《W1-W4 开发清单》**：风控红线（§12）、时延账（§5.5）、配额与分条的既有约定
- **《开发进度追踪》**：进度唯一事实来源，W5 完成后在其中更新能力清单与测试基线
- 提交信息：`feat(W5-1): ...` / `fix(W5-2): ...`
