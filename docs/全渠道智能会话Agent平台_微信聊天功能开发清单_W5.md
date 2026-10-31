# 全渠道智能会话 Agent 平台 — W5「读完整再回」消息聚合开发清单

> 本文档是 W5 批次的**唯一任务来源**。风控红线沿用
> 《微信聊天功能开发清单_W1-W4》§12，时延账沿用其 §5.5，此处不重复。
>
> 文档状态：**阶段 0-2 已实现并通过全量闸门（2026-10-31）**；阶段 3（连发语料与
> 覆盖度指标）待做，见 §7。参数：**静默窗 1.5s / 硬上限 10s / 单批 5 条**（用户确认）。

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

### 5.2 参数（用户已确认）

| 配置 | 值 | 说明 |
|---|---|---|
| `NEXUS_AUTO_REPLY_MERGE_QUIET_SECONDS` | **1.5** | 静默窗。≤ `think_delay` 下限，所以单条消息零额外延迟 |
| `NEXUS_AUTO_REPLY_MERGE_MAX_WAIT_SECONDS` | **10.0** | 硬上限。到点无论还在不在说都回 |
| `NEXUS_AUTO_REPLY_MERGE_MAX_MESSAGES` | **5** | 超过则取**最后** 5 条 |

### 5.3 等待逻辑（为什么不是简单 sleep 一个窗口）

```text
1. think_delay 已经等过 2~8 秒 —— 绝大多数情况下这一批早就说完了
2. 重查后看批尾的年龄：
     tail_age >= quiet                → 立即生成（最常见，无额外等待）
     tail_age <  quiet                → 再等 (quiet - tail_age)，且不超过剩余 max_wait
3. 最多再重查 2 轮（有界，不做无界循环）
```

**为什么必须有界**：时钟在单测里是固定的（`FixedClock`），无界循环会挂死。
轮数上限同时也是 max_wait 的兜底。

### 5.4 六条边界规则（每条都有明确理由）

| # | 规则 | 理由 |
|---|---|---|
| 1 | 只合并**同一个会话** | 跨会话合并会让 A 群的上下文被用来回答 B 群 |
| 2 | 群里**只合并 directed 消息**，遇到第一条非 directed 就停 | 否则 `@` 之后别人的闲聊会被当成"要回答的内容"，答非所问 |
| 3 | 上限 5 条，超了取**最后** 5 条 | 刷 20 句时人也是回最后几句；更早的标记 `merged_overflow` 不丢审计 |
| 4 | **媒体消息（无文本）出现即 flush**，不再等静默 | 「发了张图」不该陪等 1.5 秒 |
| 5 | **短指令绕过窗口**：命中"整句就是一个短词"（确认/取消/停）时立即处理 | 会话内遗忘确认依赖这个判定，被合成就废了 |
| 6 | 一次只允许一个会话在生成 | 现有全局单飞已保证，合并后更要守住 |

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

## 6. 为什么这是「零额外延迟」

原有时延账（W1-W4 文档 §5.5）：`think_delay` 2~8s 已经存在于生成之前。

| 情形 | 现在 | 合并后 |
|---|---|---|
| 单条消息（距今 >1.5s） | think_delay 2~8s | **完全不变** |
| 连发 3 条（间隔 1s，批尾距今 0.2s） | 3 次 think_delay + 3 次生成 + 3 条发送 | 1 次 think_delay + 最多 1.3s 静默 + 1 次生成 + 1 条发送 |
| 话痨连续发不停 | N 条消息 N 条回复 | max_wait 10s 到点回 1 条 |

**净效果：总延迟下降、发送条数下降、模型调用次数下降。** 风控上只会更安全。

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

### 阶段 3：可度量（卖点落地）——**待做**
- 评估集新增**连发语料**：一条完整需求被拆成 3~4 条，最后一条才是关键信息
- 两个新指标：
  - `merged_coverage`：批内每个子问题是否都被回应（不是只看"回没回"）
  - `reply_per_burst`：每批平均回复条数（越低越像人，但不能低到漏答）
- **验收**：基线数字落 `tests/eval/baseline.json`，且 `missed` 不上升
- **为什么单独立一批**：用例结构要从"一条语料"变成"一组语料"，`merged_coverage`
  还需要一次判定调用。混在阶段 1-2 里做，会让"聚合对不对"和"指标怎么算"
  两个问题互相掩盖。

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

**真链路验证（真实 DB + 真实 DeepSeek，只花 1 次调用）**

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

**还没做**：阶段 3。原因是它要改评估集的用例结构（一条语料 = 一组消息而不是一条），
并且 `merged_coverage` 需要一次判定调用，属于独立的一小批工作。


---

## 8. 风险登记

| 风险 | 触发条件 | 后果 | 缓解 | 残余 |
|---|---|---|---|---|
| 合并导致该回的不回 | `select_turn` 截断规则写错 | "我问了三件事它只答一件"，比慢更糟 | 阶段 3 的 `merged_coverage` 指标；`missed` 不得上升 | 中 |
| `chat_actions` 漏写 | 新增决策路径忘了写 | 同一批被反复重判、反复烧模型调用 | 集成测试断言行数；`merged` 行是硬需求 | 低 |
| 配额口径被污染 | 给 N 条都写 `reply` | 配额虚缩 N 倍，用户又遇到"只回一次" | 只批尾写 `reply`；测试断言配额只算 1 | 低 |
| 群里把闲聊并进回复 | 未按 directed 截断 | 答非所问，社交尴尬 | 规则 2 + 单测 | 中 |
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
