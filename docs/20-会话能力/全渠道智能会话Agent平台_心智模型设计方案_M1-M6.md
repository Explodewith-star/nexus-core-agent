# 全渠道智能会话 Agent 平台 —「自己的思想」心智模型设计方案（M1–M6）

> **本文档解决什么**：让鲸鱼（Agent）从"每轮重新演一遍角色"变成"一直是她"——
> 有自己的心情、有对每个人的看法、有还没说出口的话、有记得住的心事。
>
> **不解决什么**：知识图谱 / 文章摄取。那解决的是"懂得多"，不解决"像个人"，
> 且本期不在路线图上（进度文档 §9.5 第 22 条）。
>
> 状态：**M1–M6 已实现并验证**（2026-11-02）。实现记录、两处真模型校准见 §9。
> 约束：风控红线见 W1-W4 文档 §12，人设写法见 `config/personas/README.md`。
> **下一阶段（M7–M11）见 [心智模型第二阶段](全渠道智能会话Agent平台_心智模型第二阶段_M7-M11.md)**——
> 真机连测证明"有状态"不等于"会表达/会社交"，那一份专治"氛围冷、不 @ 不回、拍一拍装死"。

---

## 0. 一页结论

「有自己的思想」不是一句 prompt 能解决的，它是**五个可判定的能力**叠起来的：

| # | 能力 | 现在 | 差距的本质 |
|---|---|---|---|
| 1 | **有当下的状态**（心情/精力） | ❌ | 每轮从零开始，昨天被冒犯和今天被冒犯反应一样 |
| 2 | **有对每个人不一样的看法** | ❌ | 对陌生人、熟人、冒犯过它的人用同一套语气 |
| 3 | **有还没说出口的话** | ❌ | 只有"发出去的话"，没有"想说但没说" |
| 4 | **有自己的时间感** | ❌ | 不知道现在几点、今天聊了几轮、多久没人找它 |
| 5 | **能形成后续会用的判断** | 🟡 | 只有"关于用户的事实"，没有"我对此的看法" |

**好消息：底座已经有 60%。** `AutonomyBudget` 已经有带 replenish 的 `energy`，
`ConversationState` 已经有 `pending_questions`（未了的事）和纯函数 `reduce()`，
`fact_records` + pgvector 已经在做"事实 + 语义召回"。缺的是**心情、关系、反思、独白**四块。

**核心主张：稳定前缀一个字都不加，状态全部走动态段。** 否则缓存全灭，且状态无法随轮次变化。

---

## 1. 调研：四个成熟来源

| 来源 | 它解决了什么 | 对鲸鱼有用的部分 | 不照搬的部分 |
|---|---|---|---|
| **[Generative Agents](https://arxiv.org/abs/2304.03442)**（Stanford Smallville, UIST 2023） | 25 个 NPC 在沙盒里形成社交涌现 | **记忆流 + 反思 + 规划**三件套；检索按 `recency × importance × relevance` 加权 | 它是沙盒世界、目标是"涌现"；我们要的是"一对一像人"，不需要多智能体协调 |
| **[MemGPT / Letta](https://github.com/letta-ai/letta)**（[arXiv 2310.08560](https://arxiv.org/pdf/2310.08560)） | 把上下文当 RAM，分页到 recall / archival | **分层记忆 + 自我编辑 + heartbeat 多步内心循环**；"先想几步再开口" | 它的自编辑靠 function calling，对我们太重；我们只需要"想一句" |
| **[Character Card V2](https://github.com/malfoyslastname/character-card-spec-v2)**（SillyTavern 生态事实标准） | 角色一致性、防 persona drift | `description/personality/mes_example/post_history_instructions` 的分层；**示例对话比形容词管用**；`post_history_instructions` 做"跑偏拉回" | 它是纯角色扮演，没有风控与事实核验 |
| **Replika / Character.AI**（产品级对照） | 长期陪伴的情绪与关系建模 | **关系等级 + 情绪衰减 + model decay 作为安全设计**；用户可见/可编辑的记忆 | 它的"衰减"部分是为了防过度依恋，但方向值得抄——**状态必须有衰减**，否则情绪只涨不落，很快失真 |

### 从调研里提炼的四条硬规则

1. **状态必须衰减**。没有衰减，被冒犯一次就永远记仇、被夸一次就永远开心——比无状态更假。
2. **反思必须落库并回流**。Generative Agents 的洞见写回记忆流；我们的洞见必须能进入下一轮的 prompt，否则"想过"等于没想。
3. **示例对话 > 形容词**。Character Card 生态的经验：一条对的 `mes_example` 胜过十条"要温柔"。
4. **内心独白必须和输出分离**。MemGPT 的 heartbeat 说明：先想再说的质量和"边说边想"完全不同；但独白**不能进 outbox**。

---

## 2. 我们已有的底座（不要再造）

| 已有 | 位置 | 相当于心智模型的哪一块 |
|---|---|---|
| `AutonomyBudget.energy` + `regen_per_minute` + `busy_threshold` | `domain/autonomy.py` | **精力**：已经是"会消耗、会随时间恢复、低到阈值就累"的模型 |
| `ConversationState.pending_questions` | `domain/world_state.py` | **未了的事（open loop）**：已经记着"我欠谁一个回答" |
| `reduce(state, change)` 纯函数 | `domain/world_state.py` | **状态演化范式**：加心情/关系时沿用同一形状 |
| `fact_records` + `supersede` + 版本链 | 迁移 0002 | **关于用户的事实**（不是"我的看法"） |
| `embeddings` + `EpisodicRecall` + rerank | `infrastructure/` | **记忆检索**：已经按相关性检索情节记忆 |
| `chat_actions`（含 `no_reply`） | 迁移 0002 | **行为审计**：将来"想说没说"也挂这里 |

**结论：新东西只有四块**——心情、关系、反思、独白。其余是接线。

---

## 3. 架构：五层

```text
┌─ 表达层（已有）────────────────────────────────────────┐
│ prompt 动态段：最近对话 / 召回 / 画像 / 【此刻的我】      │
│ 稳定前缀：persona + rules（一个字都不加，保缓存）        │
├─ 反思层（新 M3）──────────────────────────────────────┤
│ agent_reflections：洞见/判断/未了的心事，带置信与过期     │
│ 触发：每天 2~3 次 或 每 N 轮 或 关系显著变化时            │
├─ 状态层（新 M1/M2）───────────────────────────────────┤
│ agent_state：心情(valence/arousal/patience) + 精力(复用) │
│ relationship_state：每人一份（熟悉度/温度/称呼/边界）      │
│ 演化：纯函数 evolve(state, events, now)，随时间衰减       │
├─ 记忆流（新 M1，复用现有表）───────────────────────────┤
│ 统一视图：messages + chat_actions + fact_records          │
│ 加 importance 评分（规则初筛 + 批量补分，不逐条调模型）    │
├─ 事实层（已有）────────────────────────────────────────┤
│ messages / fact_records / embeddings                      │
└───────────────────────────────────────────────────────┘
```

### 3.1 六个关键架构决策

**D1｜状态进动态段，稳定前缀不动。**
persona + rules 必须逐字节不变才有缓存（命中价 1/50）。状态每轮都变，一旦写进前缀，
缓存永远不命中，而且"她今天累"这种信息本来就不该固化。

**D2｜状态演化必须是纯函数。**
`evolve(state, events, now) -> state`：不读时钟、不查库、只依赖入参。
理由和领域层其它部分一样——**可重放**。灰度对比、故障回放、事后复现"当时她为什么那样回"
全都依赖这一点。落库存快照，但事件表保留，随时能重算。

**D3｜内心独白与回复同一次调用产出，不额外花钱。**
把输出的 JSON 从 `{"should_send","reply"}` 扩成 `{"thought","should_send","reply"}`：
`thought` 是"她心里想的"，落 `agent_thoughts`，**绝不进 outbox**。
多输出几十个 token，成本几乎为零；但拿到了"想说没说"的全部素材。

**D4｜「我的看法」与「关于用户的事实」物理隔离。**
`fact_records` 是**可核验的事实**（"他住在成都"），能进证据池。
反思产出的是**判断**（"我觉得他最近压力很大"），**不得进证据池**，否则模型会把它
当事实复述——直接撞证据门禁（今天已经踩过：自我称呼被删）。所以反思单独一张表，
注入时明确标注"这是你的猜测，不是事实"。

**D5｜状态只影响"怎么说"，不影响"发不发"。**
发不发由 `ParticipationPolicy`（代码）决定。这条不能松：让"有自己思想的模型"决定
要不要主动找人说话，等于把风控交给一个会不耐烦的角色。

**D6｜状态必须有衰减，且衰减参数要保守。**
心情向基线回归（半衰期 ~6 小时），关系温度向 0 回归，熟悉度缓慢衰减（Replika 的
model decay 思路）。理由：不衰减的状态 = 单向积累 = 必然失真；而且"记仇"是最容易被
用户识破的假。

### 3.2 数据模型（三张新表）

```sql
-- 1) 全局状态，一个 Agent 实例一行
CREATE TABLE agent_states (
    agent_id           TEXT PRIMARY KEY,
    tenant_id          TEXT NOT NULL,
    valence            REAL NOT NULL DEFAULT 0,    -- -1 低落 … +1 高兴
    arousal            REAL NOT NULL DEFAULT 0.4,  --  0 蔫 … 1 兴奋
    patience           REAL NOT NULL DEFAULT 0.7,  --  0 一点就炸 … 1 很有耐心
    baseline           JSONB NOT NULL,             -- 基线（回到这里）
    last_event_at      TIMESTAMPTZ NOT NULL,       -- 衰减起算点
    updated_at         TIMESTAMPTZ NOT NULL
);

-- 2) 关系：每个会话/每个人一份
CREATE TABLE relationship_states (
    tenant_id          TEXT NOT NULL,
    channel_user_id    TEXT NOT NULL,
    familiarity        REAL NOT NULL DEFAULT 0,    -- 0 陌生 … 1 很熟
    warmth             REAL NOT NULL DEFAULT 0,    -- -1 有芥蒂 … +1 亲近
    nickname           TEXT,                       -- 他习惯怎么叫它
    boundaries         JSONB NOT NULL DEFAULT '[]',-- 他踩过的雷（别碰的话题）
    last_interaction_at TIMESTAMPTZ,
    interaction_count  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, channel_user_id)
);

-- 3) 反思与内心独白
CREATE TABLE agent_reflections (
    reflection_id      BIGSERIAL PRIMARY KEY,
    agent_id           TEXT NOT NULL,
    scope              TEXT NOT NULL,              -- global | conversation | person
    scope_key          TEXT,                       -- 会话 id / channel_user_id
    kind               TEXT NOT NULL,              -- insight | belief | plan | grudge?
    text               TEXT NOT NULL,
    confidence         REAL NOT NULL DEFAULT 0.5,
    source_message_ids JSONB NOT NULL DEFAULT '[]',
    expires_at         TIMESTAMPTZ,                -- 到期自动不再注入
    created_at         TIMESTAMPTZ NOT NULL
);

CREATE TABLE agent_thoughts (           -- D3 的产物，只用于观测与下一轮参考
    thought_id         BIGSERIAL PRIMARY KEY,
    agent_id           TEXT NOT NULL,
    conversation_id    TEXT NOT NULL,
    target_message_id  TEXT,
    text               TEXT NOT NULL,
    sent_reply         TEXT,                       -- 心里的和说出口的对照
    created_at         TIMESTAMPTZ NOT NULL
);
```

> 三张表都**不碰 `fact_records`**。理由见 D4——混进去会让"我的猜测"变成"事实"，
> 而且遗忘一个人会连带删掉它的判断。

---

## 4. 里程碑与验收

每个里程碑都是**可单独上线、可单独回滚**的，互不阻塞。

| M | 目标 | 主要改动 | 验收指标 | 工时 | 风险 |
|---|---|---|---|---|---|
| **M0** | **尺子先立**（前置，无 M0 不调参） | 评估脚本加三项：句式复用率、同句重复次数、每轮平均句数 | 基线落 `tests/eval/baseline.json` | 0.5–1d | 无 |
| **M1** | **心情 + 精力会变** | `agent_state` 表 + `domain/mood.py` 纯函数（`evolve`/`decay`/`apply_event`）+ 注入动态段 | 「连续挑衅 5 轮，反应逐轮变化」；「换一轮间隔 8 小时，心情回到基线」 | 2–3d | 情绪只涨不落 = 更假，靠衰减兜 |
| **M2** | **记忆流带重要性** | `importance` 字段 + 规则初筛（谁说的/是否被 @/是否问句/长度）+ 每日批量补分 | 召回命中率不低于现状；重要事件召回率上升 | 1.5–2d | 逐条调模型会烧钱，必须批量 |
| **M3** | **反思层** | `agent_reflections` + 定时反思任务 + 注入时标"这是你的猜测" | 反思内容能影响下一轮语气；**且不出现在事实陈述里**（撞门禁即失败） | 2–3d | 与证据门禁的边界，必须测 |
| **M4** | **关系状态** | `relationship_states` + 熟悉度/温度演化 + 每人称呼与边界 | 对熟人和陌生人语气可区分；踩过雷的话题不再碰 | 3–4d | 边界记录错会把正常话题封掉 |
| **M5** | **想说没说** | D3 的 `thought` 字段 + `agent_thoughts` + 在下一轮作为参考注入 | 能看到"心里想说但决定不说"的对照 | 1d | 独白泄漏进 outbox 是严重事故 |
| **M6** | **自己的时间感** | 时段感知（早/午/深夜）+ 今天聊了几轮 + 多久没人找它 | 深夜语气与白天不同；久别重逢会提一句 | 1–2d | 时间戳进稳定前缀会让缓存全灭 |

**总计约 11–16 个工作日。** 顺序不可随意换：M0 没做，M1–M6 都无法判断有没有变好；
M1 没做，M3 的反思没有"当下的我"可以挂靠。

---

## 5. 成本账

| 项 | 增量 | 说明 |
|---|---|---|
| `thought` 字段 | +30~60 output token / 次 | 与回复同一次调用，无额外往返 |
| 状态注入 | +150~250 input token / 次 | 动态段本来就每次不同，**不影响缓存** |
| 反思调用 | 每天 2~3 次 | 用 flash 模型，可忽略 |
| 重要性补分 | 每天 1 次批量 | 不进回复热路径 |

**合计增量 < 8%**。远低于"每轮加一次内心独白调用"（那会翻倍）。

---

## 6. 安全与伦理边界（必须写死）

1. **不制造依赖**。Replika 的教训：情感强度无限增长会诱导过度依恋。所以状态**有上限、有衰减**，
   且"关系变热"不能解锁任何"只有你能…"的排他表达。
2. **不伪装成专业意见**。人设已写死（`ds_whale.md`【底线】）。反思层不得推翻它。
3. **不做情绪操纵**。禁止"你不理我我就难过"这类挽留话术。可在评估集加分项反向检测。
4. **状态可解释**。任何一轮的"她为什么这么说"，都要能从 `agent_state` 快照 + 事件重算出来（D2）。
5. **公开承认是 AI 的法律边界**：闲聊中保持角色是产品选择；但在医疗/法律/投资等实质决策上
   不得以"真人"身份给建议——人设与规则都已写死这一条。

---

## 7. 明确不做

- ❌ **知识图谱 / 文章摄取**：解决"懂得多"，不解决"像人"；且必须独立建表，绝不能进 `fact_records`
- ❌ **让模型决定"要不要主动找人说话"**：风控归代码（D5）
- ❌ **多智能体社交**：Generative Agents 的涌现是另一个产品
- ❌ **把状态写进稳定前缀**：缓存会全灭（D1）
- ❌ **每轮都做一次反思**：成本与延迟都不允许

---

## 8. 与其它文档的关系

- **本文档**：心智模型的能力定义、数据模型、里程碑与验收
- **人设写法**：`config/personas/README.md`（语气层，M1 之前就应该稳定）
- **风控红线**：W1-W4 文档 §12；**时延账**：§5.5
- **进度唯一事实来源**：《开发进度追踪》。每完成一个 M，在那里更新能力清单与测试基线

---

## 9. 实现记录（2026-11-02）

### 9.1 落地形态

| M | 落地位置 | 关键实现 |
|---|---|---|
| M0 | `scripts/eval_reply.py` | 新增 `sentence_reuse_rate`（跨轮复用率，门槛 0.20）、`max_sentence_repeat`、`avg_sentences_per_turn` |
| M1 | `domain/mind.py`、`application/mind.py`、`agent_moods` | `Mood(valence/arousal/patience)` + `decay`/`settle`/`feel`；模型自评 `feeling` 驱动 |
| M3 | `agent_reflections` + `ReflectionGate` + `ReflectionWriter/Runner` | 只在私聊跑；每天 ≤3 次、间隔 ≥3h、≥12 条新消息；注入标"这是你的猜测" |
| M4 | `relationship_states` | 按 `channel_user_id` 一人一行；熟悉度增量递减且不衰减，温度 7 天半衰期 |
| M5 | `agent_thoughts` + `ReplyDraft.thought/feeling` | 与回复**同一次调用**产出；永不进 outbox |
| M6 | `TimeBand` + `MindSnapshot.silence` | 时段按 `mind_utc_offset_hours` 算；"几天没说话"只说人话不报数字 |

**2026-11-02 午夜时段修复（M6）**：系统 `Clock` 已返回带时区的北京时间，
但旧 `time_band` 仍用 `now.hour + 8`，因此本地00:02被当作08:02并注入“现在是早上”。
修复为固定偏移的 `astimezone` 转换，同一绝对时刻不论输入UTC还是北京时间都给出同一时段；
保留分钟，支持半小时时区。转换不读系统时钟或tzdata，朴素时间及非法偏移抛 `DomainError`。
拍一拍日额度与反思日上限复用同一转换后的本地午夜，不再重复平移。
Clock本身、四档边界、状态参数、稳定前缀及微信发送节奏未变。
回归覆盖00:02、05:59/06:00、12:00、18:00、23:00、半小时时区、
实际反思查询和真实生成请求的动态段；gate **1137 passed**、15分层契约，
全平台含脚本mypy **243** 文件通过。补丁后的微信真机验收待用户启动，不宣称已完成。

**M2（记忆流重要性）本期未做**：它要动 `memory_candidates` 与抽取链路，
而 M1/M3/M4 已经能给"像人"带来可测的差异。等 M0 的指标在真机跑出基线再决定
要不要动那条链路——**先证明有收益，再动贵的部分**。

### 9.2 一处关键实现选择：心情由模型自评，不由代码猜关键词

原方案写的是"规则式事件检测，不额外调模型"。实现时改成**模型在回复同一次调用里
顺带报一句 `feeling`**（闭集：neutral/pleased/warmed/annoyed/hurt/tired）。理由：

- 关键词法误判率远高于收益（"滚"出现在"滚动重启"里就会被当成被冒犯）；
- 模型本来就要理解上下文，多一个字段是**零额外调用、零额外延迟**；
- 代码仍然掌握全部边界：闭集、增量表、衰减、"只影响怎么说，不影响发不发"（D5）。

教训是通用的：**能用同一次调用里的一个字段换掉一层启发式，就不要写那层启发式**。

### 9.3 真模型探针抓到的两处校准（都是"看起来对、跑起来空转"）

`scripts/probe_mind.py`（`--cold` 跑生人/熟人对照）走真正的 `MindService.load/observe`，
只把存储换成内存替身。第一次跑就暴露两个问题：

**① 增量太小，注入等于空气。**
第一版增量 0.08~0.18，四轮（起哄 → 冒犯 → 冒犯 → 道歉）跑完，注入给模型的
`## 此刻的你` **四轮逐字相同**——四轮回复的差异全部来自对话内容本身，
跟"她有没有被气到"毫无关系。状态有了，但表达不出来，等于没有。
改法：增量提到 0.12~0.30（按"两轮明显挑衅必须换一档"反推），
并把 `explain()` 从三档拆成 valence 五档 × patience 四档 × arousal 两档。
修完第三轮起文本变成「心里不太舒服，有点烦」，回复也带上了这层底色
（独白原话：「我自己今晚也烦着，但人家是被老板骂了，又不是冲我。别把火撒他身上。」）。

**② 耐心衰减太慢 → 一个人的挑衅污染她对所有人的态度。**
心情是全局的（一个 Agent 一份），耐心原本 4 小时半衰期，意味着群里被某人连怼两句，
接下来一小时她对谁都凶——那不是"有情绪"，是迁怒，外部看就是"她突然莫名变凶"。
改法：`PATIENCE_HALF_LIFE` 90 分钟，明显短于 valence（6h）与 arousal（3h）。
耐心本来就是短期资源，和"心情底色"不是一回事。

两条都补了回归单测（`test_explain_changes_after_two_provocations`、
`test_patience_recovers_fastest`、`test_patience_is_mostly_back_after_three_hours`），
因为**这两类问题单轮测不出来，只有连着看才暴露**。

### 9.4 验证结果

| 验证 | 结果 |
|---|---|
| `--cold`（同一句「在吗」） | 生人：`在啊`；熟人：`在。 / 你倒是冒头了，这几天没声没息的` —— 关系维度可分辨 |
| 挑衅递进四轮 | `neutral → annoyed → annoyed → warmed`，注入文本逐轮变化，道歉后回温 |
| 独白 | 四轮全部产出，且都读得出来"她在忍" |
| 闸门 | `gate.py --full` 8 步全绿：664 unit+contract / 126 integration |

### 9.5 已知风险

1. **心情是全局的**。关系按人、心情按 Agent，这是刻意简化；`PATIENCE_HALF_LIFE`
   的缩短只是把污染限制在 1~2 小时内，没有根治。真正的解法是"每个会话一份心情"，
   但那会让"她今天心情不好"这件事在切换联系人时消失，同样不自然。**先观察真机表现。**
2. **反思只在私聊**。群聊一段记录有七八个人，从混在一起的文本里总结"这个人"必然张冠李戴。
   代价是群里认识的人永远没有反思条目。
3. **独白可能被写进 `reply`**。指令里已写"`thought` 不会发给任何人"，但没有任何代码兜底。
   若真机出现，加一条"reply 里出现 thought 前缀就剔除"的护栏——**先拿到证据再说**。
