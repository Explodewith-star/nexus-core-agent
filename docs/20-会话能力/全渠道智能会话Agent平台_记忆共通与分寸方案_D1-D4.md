# 记忆共通与分寸方案（D1–D4）

> **唯一原则（用户 2026-11-17 定）**：像人一样——**记忆是共通的**，但**知道什么该说、什么不该说**。
>
> 一句话版本：**默认共享，按敏感度上锁，拿不准就问**；人按 wxid 绑定，关系靠结构化图谱；说话不像机器。

---

## 0. 这份方案要解决的事（全部来自实跑的原文）

| 现象 | 原文证据（2026-11-17 实跑） |
|---|---|
| 教过的东西换个会话就没了 | 11:01 私聊教会全诗 → 13:15 群里「我教你的那段语录你还记得不」→「开头有印象，后面记不全了，你再念两句我就接上了」→ 13:17 用户「哎 我都快念完了你还没想起来」 |
| 同一秒、两个会话，一对一错 | 11:34 私聊完整背出《呐喊》全文；**同一秒**群里被要求"来这段"，她现编「不是怕了，是懂了——喊给不想听的人，不如闭嘴走过去」 |
| 介绍人进不了记忆 | 13:48 用户隆重介绍「这位是你洋哥」「你可以叫他松洋师傅」→ **这两条消息的 chat 任务 3 次全失败**（`task_execution_failed`）→ 13:50「还是上下文，没写进长期记忆」 |
| 她开始像说明书一样讲自己 | 「不是长期记忆，就在当前上下文里。你重启或换会话，我就背不出来了」/「没单独走记忆库那条路」/「没原话没时间戳」/「不是永久存档」/「还是上下文」 |
| 说话不像人 | 「行吧我认，这狗子躺得也太没形象了」/「正版我认的是九十四劫那段」；8 条回复在解释自己的记忆机制；5 条用「不是 A，是 B」句式 |

---

## 1. 现状为什么会这样（三层，按因果排）

### 1.1 存储层：**"记忆"没有"人"这个主键，只有"会话"**

| 现有载体 | 主键/索引 | 跨会话能力 |
|---|---|---|
| `messages` + `embeddings` | 按 `conversation_id` 取 | 默认不可跨 |
| `episode_records` | `subject_channel_user_id` + `conversation_id` | 可跨，但**要模型判 meal/leisure/significant**，`quote`≤300，30/120 天衰减 |
| `fact_records` | `subject_identity_id`（跨会话✅） | 但**谓词是封闭的 13 个**（nickname/city/occupation…），装不下"她学过的一段话" |
| `person_encounters`（昨天新增） | 人×会话 | 只有"见过"的事实，没有"他是什么人" |
| `social_relationships` | 人 | familiarity/warmth/attitude 三个数，没有关系结构 |

**结论**：数据是按**会话**组织的，而人要的是按**人**组织的。这是根因，不是参数问题。

### 1.2 读取层：一个开关同时管了两种完全不同的东西

昨天我把"群里不跨会话"写成了硬门禁（防止把 A 群的私事搬进 B 群）。但：

| 内容 | 该不该跨 | 实际 |
|---|---|---|
| 第三方说过的话（别人的隐私） | 不该 | 挡住了 ✅ |
| **用户教给她的知识**（语录/设定/规则/她背过的东西） | **该** | **也被挡住** ❌ |

用户看到的就是"我教了她，她在别的群装不认识"。

### 1.3 写入层：人物信息进不去

1. **抽取主体恒等于发言人**：`extract_memory` 的 `subject_identity_id` = 发送者。「这是洋哥，做开发的」→ 要么记在"介绍人"名下，要么因"不是自述"被 `MemoryValidator` 拒（历史统计：67 条候选 36 条因 `self_reference_missing` 被拒）。
2. **名字↔人没有映射**：`identity_aliases` **0 行**，`social_names` 只有 3 人。`洋哥`/`松洋师傅` ↔ `wxid_vjxd2y9fhbd422` 无任何关联。
3. **群成员显示名全空**：通道只从消息行取 `nick_name`（群消息行没有），没去 contact 表兜底 → 熟人册渲染出来是 `wxid_vjxd2y9fhbd422`。

---

## 2. 业界怎么做（调研结论，只取能落地的）

### 2.1 记忆的"可见性"是学界与工业的共同必备字段

| 来源 | 做法 | 我们取什么 |
|---|---|---|
| **AIM**（Microsoft Research, 2026） | 记忆条目**动态分成 private / public**，靠**索引级访问控制**保证 private 只对 owner 可检索；MUMBench 上可见性分类 **96.0%** | ✅ **"每一条记忆自带可见性"**，而不是"每个会话一个范围"。96% 说明"自动分类"是可行工程，不是幻想 |
| **MaRS**（arXiv:2512.12856，2025） | 记忆是**带类型的节点**，必带 `provenance`（来源/**consent status**）、`sensitivity`、`token-weight`；关系边支持"沿 derivesFrom 继承敏感度"；遗忘有审计理由 | ✅ **provenance + consent 是必填字段**；✅ **敏感度可继承**（教了一条，它的派生也锁）；✅ 审计理由（我们已有 `forget_requests`） |
| **Zep / Graphiti** | 双时态（valid_at/invalid_at × created_at/expired_at）+ 非破坏失效 + 实体消解 | ✅ 只取**双时态思想**（我们 `fact_records` 已是同构） |
| **Mem0** | 抽取→向量查重→LLM 决定 ADD/UPDATE/DELETE/NOOP；检索走混合 | ✅ 取"写入端去重与更新"（已有） |
| **Letta / MemGPT** | core / recall / archival 三层，模型自己 paging | ❌ 弃：回合与成本不可控，与"模型不决定发不发"冲突 |

**关键结论**：**可见性/敏感度必须是记忆条目自己的属性**，不是"会话类型"的属性。我们昨天把它做成会话级开关，方向就错了。

### 2.2 "人物关系"到底要不要上图数据库

| 方案 | 依赖 | 适合 | 我们的判断 |
|---|---|---|---|
| **Graphiti / Zep** | Neo4j 或 FalkorDB（外部服务） | 时间推理、审计级多跳 | ❌ 弃：为一台单租户微信机器人多跑一个图库，运维/备份/安全全是净成本 |
| **Mem0 graph** | 默认内嵌，生产上外部向量库 | 个性化 | ❌ 弃：它解决的是"事实抽取"，我们已有 |
| **Cognee** | 内嵌（SQLite/LanceDB/Kuzu），图管道可配 | 多跳检索 | ⚠️ 备选：多跳基准最好，但引入一整套 ECL 管道 |
| **关系表 + 递归 CTE（Postgres）** | **零新依赖** | ≤2 跳的人物关系 | ✅ **选这个** |

**量化依据**：当前 8 个主体 / 27 条活跃事实 / 13 条接触记录。一年后乐观估计 <500 人、<5000 条关系边。这个规模下：
- 2 跳查询在 Postgres 递归 CTE 上 <10ms；
- 需要的是**结构**（谁和谁什么关系、什么时候、从哪句话来），不是图数据库的遍历性能。

> 与多跳基准的结论并不矛盾：那些基准是**文档多跳**（跨文档连点），我们是**人物关系**（点数 <500、度数小）。收益来自"有关系这张表"，不来自"用图库存它"。

**因此**：建模成 Postgres 的 `persons` + `person_edges` + `person_aliases`，直接用"人表/关系表"这种传统系统形态——正好是用户说的"像传统系统的用户表"，只是服务于让 AI 理清人物关系。**留一个 `PersonGraph` 端口**，将来真需要 3 跳以上再换 Kuzu/Graphiti，调用方不改。

### 2.3 "AI 味"是可以量化的

有一组中文对照语料统计（329 篇人写 vs 300 篇模型写），给出**频率锚点**：

| 写法 | 人写 | 模型写 | 我们的今日实测 |
|---|---|---|---|
| 「不是……而是……」类先否定再肯定 | 低 | 显著偏高 | 97 条回复里 **5 条**（11:35/11:39/13:18/13:30/13:49） |
| 破折号 `——` | 0.80 处/千字 | 2.38 处/千字 | 出现于 09:14、11:20、11:35 等 |
| 顿号串列 | 1.78/千字 | 3.21/千字 | 偶见 |
| **谈论自身机制**（我们这个项目特有） | 0（真人不会说） | — | **8/97 条**（见 §1 表格） |

**结论**：拟人不能靠"再加一段提示词"，要**可测量 + 出站可修 + 有回归集**。

---

## 3. 方案：四根支柱

### D1　共通记忆：主键从"会话"改成"人"

**新的三层，全部以 wxid 为关联键**（用户原话："根据某个人的 wxid 进行关联查出需要检索的信息"）：

```
① person_memory     关于「某个人」：事实 / 经历 / 关系 / 称呼
                     键 = (tenant, channel_instance, subject_wxid)
                     读 = 任何会话都能读（受 D2 的锁约束）

② agent_knowledge   她自己的知识：被教的语录/设定/规则/约定/她答应过的事
                     键 = (tenant, channel_instance, agent_id) + topic
                     读 = 任何会话都能读（受 D2 的锁约束）
                     写 = 明确的教学意图 + 授权人

③ conversation_episode  会话内情节（保留现状，作为"上下文"而非"记忆"）
```

**为什么 agent_knowledge 必须独立于 fact_records**：`fact_records` 是 `(subject, predicate)` 唯一、13 个封闭谓词的"人物画像"；一段语录既不受谓词约束，也不该被"同谓词只有一条 ACTIVE"合并。硬塞进去必然要放宽唯一索引，那会破坏人物画像的语义。

**表结构（新增 `agent_knowledge`）**

```sql
CREATE TABLE agent_knowledge (
  knowledge_id      text PRIMARY KEY,
  tenant_id         text NOT NULL,
  channel_instance_id text NOT NULL,
  agent_id          text NOT NULL,
  topic             text NOT NULL,            -- 归一化的话题键（"九十四劫"/"戒烟歌词"/"报销流程"）
  kind              text NOT NULL,            -- quote / setting / rule / promise / definition
  body              text NOT NULL,            -- 原文（逐字）
  -- 分寸（D2）
  sensitivity       text NOT NULL,            -- public / internal / private / secret
  lock_state        text NOT NULL,            -- open / confirm / locked
  consent           text NOT NULL,            -- granted / pending / denied
  taught_by         text NOT NULL,            -- 教她的人的 wxid
  source_message_id text NOT NULL,
  -- 版本（解决 11:02「替换掉之前那段」的来回）
  version           integer NOT NULL DEFAULT 1,
  superseded_by_id  text REFERENCES agent_knowledge(knowledge_id) ON DELETE SET NULL
                    DEFERRABLE INITIALLY DEFERRED,
  valid_from        timestamptz NOT NULL,
  valid_to          timestamptz,
  expires_at        timestamptz,              -- 默认 NULL：授知不衰减
  recorded_at       timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX uq_agent_knowledge_active
  ON agent_knowledge (tenant_id, channel_instance_id, agent_id, topic)
  WHERE valid_to IS NULL;
```

> **自引用外键必须 DEFERRABLE**（项目已有教训：`fact_records.superseded_by` 就是因此改的）。
> **同 topic 只有一条 ACTIVE**：解决今天 11:02→11:03→11:18「九十四劫 / 九十九次劫」反复横跳。

**读侧：`KnowledgeScope` 取代昨天的会话门禁**

| 请求方 | 能读什么 |
|---|---|
| 任何会话（含群） | `agent_knowledge` 里 `lock_state = open` 的 |
| 任何会话 | `person_memory` 里关于**当前发言人**、且 `open` 的 |
| 私聊 | + 关于当前发言人 `confirm` 且已获准的 |
| 群聊 | **不读**第三方 `private/secret`、**不读**别的会话里第三方的任何内容 |

**回答"背诵/原文"类问题时禁止生成**：命中 `kind=quote` 就**逐字返回 body**，模型只负责包一句人话。今天 11:35 的"续写"就是没有这条约束。

---

### D2　分寸：自动上锁 + 拿不准就问

#### 三档锁

| 锁 | 含义 | 例子 |
|---|---|---|
| `open` | 随便说，在任何会话都能引用 | 语录、歌词、梗、公开常识、她自己的设定 |
| `confirm` | **拿不准**：先在本会话用，跨会话前**主动问一次** | 别人说过的工作安排、行程、第三方关系 |
| `locked` | 绝不说，跨会话一律不注入 | 手机号、住址、身份证、工资、病历、家庭矛盾、情感隐私 |

#### 判定（三级流水，先规则后模型）

```
① 规则命中 → 直接 locked（可解释、可审计、零成本）
   手机号/身份证/银行卡/住址门牌/密码/工资/病历/诊断/离婚/吵架/借条…
   —— 今天已有 contains_forbidden()，扩展它即可

② 教学意图且内容不含敏感模式 → open
   「记住/记一下/以后……就……/背下来/教你」+ 授权人

③ 其余 → 模型在**同一次抽取调用**里顺带产出 sensitivity（已有 rubric，成本为零）
   产出失败/不确定 → confirm（失败方向必须选"问一句"，不是"直接说"）
```

**判定结果必须落库并可审计**（MaRS 的 provenance）：每条记忆带 `sensitivity_source = rule|model|user`。

#### 主动确认（用户明确要求）

- 触发时机：**跨会话要引用一条 `confirm` 记忆时**，且当前会话不是它被教的那个会话。
- 确认句**不经模型**（沿用"遗忘确认"的既有做法：模板 + `forced_reply`），因为让模型生成"要问吗"，它会自己判断、甚至自己答"已经问过了"。
- 确认状态机：`pending` →（用户答"可以"）`granted / open`；（用户答"别说"）`denied / locked`；（超时）保持 `pending`，一律按"不说"处理。
- **确认必须在当前会话内闭环**：问一次、答一次、写 `chat_actions`（否则会被反复重扫，项目已踩过）。

#### 锁跟着人走（用户原话）

- 记忆键含 `subject_wxid`；`locked` 的可见范围 = **该 subject 本人的私聊**。
- 群聊里即便当事人自己在场，`locked` 也不注入（第三方在场）。
- 敏感度可**继承**：由一条 `locked` 记忆派生的结论默认 `locked`（MaRS 的 derivesFrom 继承）。

---

### D3　人物关系：传统"人表 + 关系表"，不上图库

#### 三张表

```
persons            （已有，补字段：canonical_name / first_met_at / source）
person_aliases     （新）别名与称呼：洋哥 / 松洋师傅 / 李孬蛋 → 同一个 person
person_edges       （新）关系边：A -[friend]-> B，双时态，带来源消息
```

```sql
CREATE TABLE person_aliases (
  tenant_id text NOT NULL, channel_instance_id text NOT NULL,
  alias text NOT NULL,                    -- 归一化（去空格、去 @）
  person_id text NOT NULL REFERENCES persons(person_id) ON DELETE CASCADE,
  alias_channel_user_id text,             -- 有时别名本身就是一个 wxid
  source_message_id text NOT NULL,
  confidence real NOT NULL DEFAULT 1.0,
  valid_from timestamptz NOT NULL, valid_to timestamptz,
  PRIMARY KEY (tenant_id, channel_instance_id, alias, person_id)
);
CREATE INDEX ix_alias_lookup ON person_aliases (tenant_id, channel_instance_id, alias)
  WHERE valid_to IS NULL;

CREATE TABLE person_edges (
  edge_id text PRIMARY KEY,
  tenant_id text NOT NULL, channel_instance_id text NOT NULL,
  subject_person_id text NOT NULL REFERENCES persons(person_id) ON DELETE CASCADE,
  object_person_id  text NOT NULL REFERENCES persons(person_id) ON DELETE CASCADE,
  relation text NOT NULL,                 -- 闭集：friend/colleague/family/classmate/couple/rival/stranger
  confidence real NOT NULL DEFAULT 0.7,
  source_message_id text NOT NULL,
  valid_from timestamptz NOT NULL, valid_to timestamptz,
  recorded_at timestamptz NOT NULL DEFAULT now(),
  CHECK (subject_person_id <> object_person_id),
  CHECK (relation IN ('friend','colleague','family','classmate','couple','rival','stranger'))
);
CREATE UNIQUE INDEX uq_person_edge_active
  ON person_edges (tenant_id, channel_instance_id, subject_person_id, object_person_id, relation)
  WHERE valid_to IS NULL;
```

#### 关系从哪来（三个来源，全部要来源可追）

| 来源 | 例子 | 产出 |
|---|---|---|
| 自我介绍/被介绍 | 「这位是你洋哥」「他是我同事」 | `person_edges` + `person_aliases` |
| 第三方陈述 | 「洋哥是我朋友」 | 边 + 主体修正（**不再记在介绍人名下**） |
| 观察推断 | 长期同群互动 | 只升 `social_relationships.familiarity`，**不产边**（推断不写事实） |

#### 她要"主动结识"（用户要求）

- 首次见某人（`person_encounters` 首次插入）→ 允许**一句**轻问：「怎么称呼你？」/「你们是同事？」——
  受 `ParticipationReason` 与配额约束，**每条消息最多一次、每天每群最多 N 次**；
- 对方回答了 → 落 `person_aliases`；回答"关你啥事" → 记 `stonewalled`/降低主动性；
- **绝不在群里追问第三方隐私**（问称呼可以，问"住哪儿/做什么的"不行）。

#### 检索（≤2 跳，纯 SQL）

```sql
-- 「洋哥是谁」：别名 → 人 → 一跳关系 → 关系里的人
WITH me AS (SELECT person_id FROM person_aliases WHERE alias = :alias AND valid_to IS NULL LIMIT 1)
SELECT ...
```

不需要图库。留 `PersonGraph` 端口以便将来换。

---

### D4　拟人：把"AI 味"变成可测指标

#### 三条硬规则（写进 prompt 与出站整形）

1. **不许谈自己的记忆机制**。不说：上下文 / 会话 / 存档 / 记忆库 / 时间戳 / 这一轮 / 永久 / 系统 / 数据库。
   只说：记不清 / 想不起来 / 忘了 / 没听你说过。
2. **「不是 A，是 B」每 10 条最多 1 次**（今天 5/97，且全部集中在解释自己时）。
3. **元叙述一律删**：解释"我为什么会记住/记不住"的句子，整句删掉，换成一句人话（"记岔了"）。

#### 出站整形（扩展 `reply.py::_deslop`）

| 修 | 例（今天的原文） |
|---|---|
| 删元叙述 | 「不是长期记忆，就在当前上下文里。你重启或换会话，我就背不出来了」→ 删整句 |
| 工程词替换 | 「没原话没时间戳」→「具体哪天我记不清了」；「不是永久存档」→「记不太牢」 |
| 书面直译 | 「正版我认的是九十四劫那段」→「我记的是九十四劫那版」 |
| 重复句式 | 同一段第二个「不是…是…」改成陈述句 |

**为什么整形而不是只靠提示词**：项目已有的两次实测教训——「可以用 parts」只触发 1/100、「可以轻轻纠正」等于没写。**给模型的选项一律写成约束，能确定性修的就在出站修。**

#### 指标与回归集

| 指标 | 门槛 | 数据来源 |
|---|---|---|
| 元叙述率（谈论自身机制） | **0** | 正则黑名单 + 人工抽检 |
| 「不是A是B」密度 | ≤1/10 条 | 正则 |
| 破折号密度 | ≤1.0/千字（人写锚点 0.80） | 计数 |
| 句首重复率 | ≤0.1 | 已有 `sentence_reuse_rate` |
| 拟人抽检 | 10 条里 ≥8 条"念出来像人" | 人工 |

回归语料直接用**今天的 97 条原文**做"改前/改后"对照（放 `tests/eval/corpus/deslop-20261117.jsonl`）。

---

## 4. 与现有代码框架的接法（不破坏 9 条契约）

| 能力 | 落点 | 理由 |
|---|---|---|
| 授知领域模型 | `conversation/domain/knowledge.py`（纯函数：正文化、敏感度继承、可见性判定） | 领域层可重放 |
| 授知存储 | `conversation/infrastructure/knowledge.py` | 表属于会话模块 |
| 关系图谱 | `identity` 模块（`persons` 已在此）+ `conversation` 的 `person_edges`？**→ 统一放 `identity`** | "人"是 identity 的核心，会话只经 `identity.api` 读 |
| 敏感度判定 | `knowledge/domain/taxonomy.py` 扩展 `contains_forbidden` + 新增 `classify_sensitivity` | 已有隐私规则在这里 |
| 确认状态机 | `conversation/application/consent.py`（纯函数）+ `forced_reply` 模板 | 不经模型 |
| 出站整形 | `conversation/application/reply.py::_deslop` | 已有 |
| 检索入口 | `conversation/application/ports.py` 新增 `KnowledgeRecall` Protocol | 新增 Port 必须同步全部 fake |

**约束遵守**：
- 领域层不读时钟（`now` 显式传入）、不查库、只抛 `DomainError`；
- 模块间只经 `api`；
- 忘链接入 `ForgetExecutor`（授知、别名、关系边都要能被"忘掉这个人"清掉）；
- 同源外键顺序：先 `persons` 再 `person_aliases`/`person_edges`；
- 自引用外键 DEFERRABLE。

---

## 5. 分期与验收

| 期 | 范围 | 用户可见 | 预估 |
|---|---|---|---|
| **D1** | `agent_knowledge` 表 + 教学意图识别 + 逐字背诵 + 跨会话读取（open 档）+ 版本管理 | 「我教你的还记得吗」在群里也能背出来 | 2 人日 |
| **D2** | 敏感度三级判定 + 三档锁 + 主动确认（模板，不经模型）+ 忘链接入 | 隐私不会外泄；拿不准时她会问一句 | 2 人日 |
| **D3** | `person_aliases` + `person_edges` + 第三方主体抽取（P7-R1）+ 群成员显示名兜底 + 主动结识（受额度） | 「洋哥是谁」答得出；介绍过的人第二天还认识 | 3 人日 |
| **D4** | 元叙述黑名单 + 句式整形 + 拟人回归集 + prompt 三条硬规则 | 不再说"我只有上下文" | 1.5 人日 |

**验收（零容忍）**：
- 私密内容跨会话泄露：**0**
- 谈论自身记忆机制：**0**
- 授知内容被"续写"而非逐字引用：**0**
- 介绍过的人在 24 小时后仍能被正确识别（跨会话）：**≥90%**

---

## 5.5 实施状态（2026-11-17 夜，本轮已完成 / 未完成）

用户当晚出门前的要求是"把整体方案做完到能统一验收再停"，所以这里如实记录到哪一步，
**没做的必须写得比做了的更清楚**，否则下一轮会以为已经验过了。

### 已完成并验证

| 能力 | 落点 | 验证 |
|---|---|---|
| `agent_knowledge` 表 | `alembic/versions/d1a2b3c4e5f6_d1_agent_knowledge.py`（生产库已 upgrade 到该版本） | 迁移 `upgrade → downgrade -1 → upgrade` 往返通过 |
| 教学意图识别（确定性规则） | `conversation/domain/knowledge.py::detect_teaching` | 单测 7 条；`记住这个：X` 落 `fact`、`记住这段话：X` 落 `quote` |
| 敏感度三级流水的规则两级 | `domain/knowledge.py::classify_sensitivity` | 单测按 SECRET/PRIVATE/INTERNAL/PUBLIC 四档，含"记住我手机号"必须被隐私黑名单拦截 |
| 三档锁 + 读侧可见性 | `domain/knowledge.py::decide_lock / visible` | 单测 9 条，含"群里即便当事人在场也不读 locked" |
| 跨消息接力（"我教你一段话"+正文） | `application/knowledge.py::_take_pending` | 单测 3 条：接得上、短应答不算正文、超时丢弃 |
| supersede / 版本 / 同秒改口 | `infrastructure/knowledge.py` | **真库**集成测试 6 条（含同秒改口不丢更新、遗忘留墓碑） |
| 背诵类逐字返回 | `domain/knowledge.py::render_knowledge / verbatim_answer` | 单测断言渲染文本含"一字不差"、`verbatim_answer` 原样返回 |
| 元叙述黑名单（出站整形） | `reply.py::_MECHANISM_KEYWORD / _drop_meta_clauses` | 单测含**边界**：开发者正经讨论"数据库加索引"必须原样保留 |
| 「不是A，是B」限频 | `reply.py::_limit_not_but_is` | 第二处塌成陈述句，第一处保留 |
| `_WITNESS_RULE` 改写 | `prompt.py` | 去掉"你只看得到当前会话"（上一版就是它的副作用） |
| 全链路装配 | `bootstrap/container.py`（`agent_knowledge_enabled` 开关） | `tests/unit`+`tests/contract` 1608 通过；ruff/mypy/import-linter 全过 |
| **引用消息可见** | `auto_reply.py::_quoted_texts / _quote_context` → `ProduceResponseCommand.quoted` → `PipelineCommand.quoted` → `GenerateReplyCommand.quoted` → `reply.py::_instruction` | 3 条管子用例 + 2 条 Prompt 用例；**图片/语音本来就能读**（通道侧附加），这次补的是纯文本 |
| **引用即教学正文** | `KnowledgeService.learn(quoted=...)` | 单测："引用一段诗 + 你给我记住吗" → `agent_knowledge` 的 body 就是那段诗 |
| **正文在前、指令在后** | `domain/knowledge.py::_body_before_instruction` | 单测：四行诗 + 「记住这段…语录」→ body 就是那四行（改前切不出来，教了个空气） |
| **索取原文时禁止现编** | `application/knowledge.py::_NO_SOURCE_BLOCK / _BLOCKED_BLOCK` | 单测：一段都没有时注入"不许现编"；被分寸挡住时注入"这个场合不能说" |
| **背诵约束写成"正向 + 堵退路"** | `domain/knowledge.py::render_knowledge` | 真实 DeepSeek 三轮实测：三种问法全部逐字背出四行；改前"只写退路"时她会答"背不全" |
| **引用正文自带指令尾行要剥掉** | `body_before_instruction` 用于 `learn(quoted=...)` | 单测 + `backfill_knowledge.py --repair`（生产库已修 1 条 83→67 字） |
| **历史授知回填** | `scripts/backfill_knowledge.py`（默认 dry-run） | 已对生产库 `--apply` 回填 3 条；`--pair` 回填 1 条（三条式教学）；`--repair` 修 1 条；重复跑幂等跳过 |
| **三条式教学（正文/指令/补充分开发）** | `KnowledgeService.learn_batch` + `_STORE_MARKERS` 扩表 | 单测：三条成一条 `quote`、正文不含"记好了"、来源指向正文那条；真实 DeepSeek 三问全部逐字 |

### 未完成（下一轮第一件）

| 缺口 | 为什么没做 | 当前行为（**安全**） |
|---|---|---|
| **D2 主动确认闭环** | 要接 `produce_response` 的 `forced_reply` 分支（模板不经模型），改动面比 D1 大 | `confirm` 档的知识**跨会话不注入**，等于"她不说"。安全方向正确，只是没问那一句 |
| **D3 `person_aliases` / `person_edges`** | 本轮把预算放在 D1/D2/D4（用户本轮最痛的是"教的话不共享"） | "最近认识谁"已由 C1 的 `person_encounters` 跨会话提供；缺的是"洋哥=松洋师傅"的别名消解与"谁和谁什么关系" |
| **D3 主动结识一句** | 依赖 `person_aliases` 落地 | 不做：她不会主动问"怎么称呼你" |
| **Cognee 适配器（可选 extra）** | POC 已全绿并记录进 §8.6，但接进项目要新开一条 import 契约 + 一个可选依赖 | 默认 `SqlRelationshipGraph` 方案即可满足；框架作为可替换实现留在 §8.6 |

### 下一步顺序（不推翻已做的）

1. **D2 确认闭环**：`confirm` 命中 → `forced_reply` 模板问一句「这个我能跟别人说吗」→ 答"可以"写 `Consent.GRANTED`、答"别说"写 `DENIED`，并**必须写 `chat_actions`**（否则同一条消息被反复重扫）。
2. **D3 两张表**：`person_aliases`（别名→人）+ `person_edges`（双时态、关系闭集）+ 第三方主体抽取（P7-R1：`subject_identity_id` 现在恒等于发送者）。
3. **主动结识**：`person_encounters` 首次插入时按"每人 1 次 / 每群每天 3 次"问一句称呼，**默认影子模式**。
4. **Cognee（可选）**：`RelationshipGraph` 端口 + `graph` extra，用同一套契约测试跑两个适配器。

---

## 6. 明确不做

| 不做 | 理由 |
|---|---|
| 上 Neo4j / Graphiti / Cognee | 单租户 <500 人规模，多一个外部服务的运维/备份/安全都是净成本；结构收益用关系表就能拿到 |
| 让模型自己决定"要不要跨会话翻记忆" | 回合与成本不可控；用确定性 scope 规则 |
| 把 `agent_knowledge` 塞进 `fact_records` | 谓词封闭 + 同谓词唯一，会破坏人物画像语义 |
| 用 embedding 判断"这条能不能说" | 敏感度是**规则+标签**问题，不是相似度问题（同"不要用 embedding 判厌恶项"的教训） |
| 让模型生成确认语 | 它会自己判断、甚至自行说"已确认"（遗忘链路的既有结论） |

---

## 7. 需要拍板的 3 件事

| # | 决策 | 我的建议 |
|---|---|---|
| 1 | **授知的作者边界**：只有 owner 教的内容能跨群，还是群里任何被授权的人都可以？ | **只有 owner + 白名单里的人**。否则有人在 A 群"教"她一句假话，她在 B 群当真话复述 |
| 2 | **保密默认值**：判定不出来时默认 `confirm`（问一句）还是 `locked`（不说）？ | **`confirm`**。`locked` 会让"她什么都不肯说"，`confirm` 最多多问一句，符合"像人" |
| 3 | **主动结识的频度**：首次见一个人可以问一句，这个"一句"给多少额度？ | **每人一次 + 每群每天 3 次**，且只问称呼/关系，不问隐私 |

---

## 8. 第三方框架引入决策（用户 2026-11-17 提议）

> 用户原话：为了工程化标准和试错成本，建议此阶段引入成熟第三方框架（Graphiti / Cognee）。

### 8.1 两家的真实约束（查的是官方文档，不是印象）

| 维度 | **Cognee** | **Graphiti / Zep** |
|---|---|---|
| 图存储 | **Ladybug**（Kuzu 改名，内嵌单文件）/ Neo4j / Neptune / Memgraph；**Postgres 适配器是 demo**，生产版是收费产品 | Neo4j 5.26+ / FalkorDB 1.1.2+ / **Kuzu 0.11.3+（已标记 deprecated）** / Neptune |
| 生产是否需要新服务 | **不需要**（Ladybug 内嵌）；也可换 Neo4j | **需要**（Neo4j 或 FalkorDB 容器）。FalkorDB **Lite 官方明确"仅供开发/测试/原型"** |
| 向量存储 | **PGVector（可用我们现有 Postgres）** / LanceDB / Qdrant… | 图库自带（pgvector 向量另需配置） |
| 关系数据库 | **可用 Postgres** | — |
| 自定义本体 | `DataPoint`（Pydantic）+ `Edge[Source, Target]` + `Literal[...]` 收窄关系名 + `identity_fields` 自动合并同名实体 | `entity_types` / `edge_types` / `edge_type_map`（Pydantic） |
| 时间语义 | 版本号 + superseded 事实保留 + 可选审计账本 | **双时态（valid_at/invalid_at × created_at/expired_at）**，业界最强 |
| 遗忘 | `forget()`：单条/数据集/整个用户；重置图与向量 | `remove_episode` |
| 抽取是否可跳过 | **可以**：`add_data_points()` 只做嵌入+建图+落 provenance，**不调 LLM** | `add_episode` 必调 LLM（另有 `add_triplet` 可绕开） |
| 迁移出口 | **COGX**（可从 Mem0/LangMem/Letta/Zep/Graphiti 导入导出） | — |
| 许可 | Apache-2.0，可关遥测（`TELEMETRY_DISABLED`） | Apache-2.0 |
| Python | 3.12 可用 | ≥3.10 |

### 8.2 结论：**引入 Cognee，但要限制在"结构化记忆与关系图"这一层**

**选 Cognee 而不是 Graphiti 的三条硬理由**：

1. **不新增服务**。Graphiti 的生产路径必须多跑一个 Neo4j/FalkorDB；Kuzu 已 deprecated、FalkorDB Lite 官方写明只用于原型。而 Cognee 的默认图引擎是内嵌文件库。
   — 我们的规模是 **<500 人 / <5000 边**，Ladybug 的"单写者、32GiB 缓冲池、128GiB 上限"这些限制对我们**不构成约束**（官方对 Ladybug 的定位原文是"good for local development, CI, and **modest single-tenant graphs**"），而我们的部署本来就是单机单租户。
2. **它的本体形状正好是用户要的"人表 + 关系表"**。官方文档给出的示例几乎是照着我们需求写的：
   ```python
   class Person(DataPoint):
       name: str
       is_a: Annotated[Role, FromIdentity()] | None = None
       metadata = {"index_fields": ["name"], "identity_fields": ["name"]}

   class PeopleGraph(DataPoint):
       people: list[Person]
       friends_with: list[Edge[Person, Person]] = []
       family_links: list[Edge[Person, Person, Literal["married_to", "sibling_of"]]] = []
   ```
   `identity_fields` 解决**同名合并/别名消解**（我们缺的 P7-R3）；`Edge[Person,Person]` + `Literal` 解决**关系类型闭集**；这正是方案 D3 手写三张表要做、且已经烧了两天没做完的事。
3. **可以只买"存储与图"，不买"抽取"**。`add_data_points()` 只做嵌入 + 建图 + 落 provenance，**不调 LLM**。这意味着：我们的隐私打码、敏感度判定、成本核算、证据围栏**全部保留在自家domain**，框架不接触原始消息。

**不选 Graphiti 的理由**：它的核心优势是双时态时间推理，而我们的 `fact_records`（`valid_from/valid_to` + supersede）已经是同构能力；为这个重复能力多维护一个图数据库服务，收益为负。

### 8.3 三条红线（否则引框架反而更贵）

| # | 红线 | 具体做法 |
|---|---|---|
| 1 | **分寸不进框架** | `sensitivity / lock_state / consent` 仍由我们的领域层判定；进框架的只有"已判定、已打码"的结构化对象。框架里**不存在** `secret` 数据 |
| 2 | **不让框架读原始消息** | 只走 `add_data_points()`（显式对象），**禁用** `cognify()/remember()` 的 LLM 抽取路径，避免二次抽取、二次计费、二次脱敏失效 |
| 3 | **Postgres 是唯一真相源** | 图是**可重建的派生产物**。`persons / person_aliases / person_edges / agent_knowledge` 主数据仍在 Postgres；遗忘时双写（Postgres 墓碑 + Cognee `forget()`），重建时以墓碑为准，**不能复活** |

### 8.4 接入位置（不破坏 9 条契约）

```
conversation/domain/*            纯函数：敏感度、锁、可见性、关系类型闭集
        ▲
conversation/application/ports.py   KnowledgeGraph / KnowledgeRecall（Protocol）
        ▲
conversation/infrastructure/graph.py   适配器：Cognee DataPoint ↔ 我们的值对象
        ▲                                  唯一 import cognee 的文件
bootstrap/container.py            组合根：装配 + 配置 provider/telemetry
```

- `import cognee` **只允许出现在 `infrastructure/graph.py`**，import-linter 加一条契约守住；
- Ladybug 文件路径进 `.gitignore`，并纳入"可丢弃"清单（丢了从 Postgres 重建）；
- 依赖固化：`cognee` 进 `pyproject.toml` 的独立 optional extra（`[project.optional-dependencies] graph = [...]`），便于一键回退。

### 8.5 引入前的 POC 门槛（不通过就不接）

在**独立 venv**（不污染项目依赖）跑下面 6 条，全绿才进项目：

| # | 验证项 | 通过标准 |
|---|---|---|
| 1 | `add_data_points()` 不触发 LLM | 只有 embedding 调用，账单可解释 |
| 2 | `identity_fields` 别名合并 | 「洋哥 / 松洋师傅 / 李孬蛋 → 1 个人」（用今天真实的三条消息） |
| 3 | `Edge[Person,Person]` + `Literal` 写入与读回 | 能存能查"friend/colleague"，类型不被放宽 |
| 4 | `forget()` 删人删边 | 删除后检索不到，且重建不复活 |
| 5 | 检索延迟与内存 | 单查询 <100ms；常驻内存 <500MB（32GiB 缓冲池必须下调） |
| 6 | 与 pgvector 共存 | 向量仍走我们 Postgres，不额外复制一份语料 |

**POC 失败时的退路**：直接回退到 §3 的纯 Postgres 关系表方案（D1–D4 本身不依赖框架），代价只是别名消解要自己写。

### 8.6 POC 实测结果（2026-11-17 晚，`cognee==1.6.8`，独立 venv）

六条门槛**全部通过**，但有 3 条与文档预期不同，必须按实测结果定实现，不能按文档想象写。

| # | 结论 | 实测证据 |
|---|---|---|
| 1 | ✅ 通过 | LLM 端点故意指到 `http://127.0.0.1:9/v1`（不可达）仍完整写入；全程零 LLM 调用 |
| 2 | ✅ 通过 | 同一 wxid 写 3 次（洋哥 / 松洋师傅 / 李孬蛋 三种称呼）→ 图上只有 **2 个 Person 节点**（另一人是别人），名称取**最后一次**。节点 id 是 `uuid5(identity_fields)`，**跨进程稳定**，用 `poc_c`/`poc_d` 两次独立运行拿到同一 UUID → 天然幂等 upsert |
| 3 | ✅ 通过 | `Edge[Person, Person, Literal["friend","colleague","family"]]` 写入后读回 `relationship_type='friend'`；另外**更简单也更适合我们**的写法同样可用：`add_data_points([p1, p2], custom_edges=[(id1, id2, "friend", {...})])`，**不需要 PeopleGraph 容器**（容器会给每个 Person 额外挂 `people` 边，是噪音） |
| 4 | ⚠️ 通过，但**必须走图适配器** | 公开 API `forget(data_id=...)` **不可用**：`ValueError: data_id requires dataset or dataset_id`——因为 `add_data_points()` 不创 dataset（这是红线 2「不走 cognify」的必然结果）。改用 `engine.delete_node(id)`：**30ms，节点与它的边一起消失**（edges 1→0）。结论：删除能力存在，但只能经 `get_graph_engine()` 适配器 |
| 5 | ✅ 通过 | 全量 `get_graph_data()` 3ms、`has_node()` 5.4ms；RSS 450MB（主要是 import 期一次性开销，不在 500MB 之上继续涨） |
| 6 | ✅ 通过，但**隔离粒度是「库」不是「schema」** | `VECTOR_DB_PROVIDER=pgvector` 指向独立库 `cognee_poc` 可用：写入 891ms、向量检索 203ms。**`VECTOR_DB_SCHEMA=cognee` 未生效**，表落在了 `public` 下。生产隔离因此必须用**独立的 database**（同实例），不要指望 schema |

**额外发现（直接影响成本模型，比原方案更省）**：

`metadata = {"index_fields": [], "identity_fields": ["wxid"]}` —— **清空 `index_fields` 就不产生任何嵌入调用**：
写入 **25ms / 21ms**，向量表 0 行，而 `identity_fields` 的合并仍然生效（同 wxid 写两次 → 1 个节点，名称更新）。
所以「按 wxid 精确查人」根本不需要向量：**人的图是零成本写的**。只有需要语义检索时才开 `index_fields`。

**由此确定的实现约束**（写进代码注释，别让后人踩回去）：

1. 人/关系节点一律 `index_fields: []` —— 我们查人靠 wxid 精确匹配，不靠相似度；
2. 删除只走 `get_graph_engine().delete_node()`，**不要**调 `forget()`；
3. 向量隔离用独立 database，不配 `VECTOR_DB_SCHEMA`；
4. `get_vector_engine()` 在 1.6.8 返回的是**句柄不是协程**，`await` 它会 TypeError；
5. `PGVectorAdapter` 没有 `has_vector()`，别照 Graphiti 的直觉写；
6. `search(query_type=SearchType.CYPHER)` 返回 `[None]`，**检索一律用图适配器的 `get_graph_data()/has_node()/query()`**，不要用 `search()`。

**必配环境变量**（缺一个就写进 site-packages 或直接崩）：

```
ENABLE_BACKEND_ACCESS_CONTROL=false   TELEMETRY_DISABLED=1   CACHING=false
SYSTEM_ROOT_DIRECTORY=<项目>.state/graph      DATA_ROOT_DIRECTORY=<同上>
ALLOW_CYPHER_QUERY=true
EMBEDDING_PROVIDER=openai_compatible  EMBEDDING_MODEL=BAAI/bge-m3   # 写 bge-m3 会 HTTP 422
EMBEDDING_ENDPOINT=https://api.siliconflow.cn/v1  EMBEDDING_DIMENSIONS=1024
VECTOR_DB_PROVIDER=pgvector  VECTOR_DB_HOST/PORT/USERNAME/PASSWORD/NAME
```

**装配顺序坑**：1.6.8 没有顶层 `setup()`，**必须先 `await cognee.run_migrations()`**，否则所有读写都抛
`DatabaseNotCreatedError: The database has not been created yet`。

**依赖安装坑**：PyPI 直连装 cognee 会卡死 20 分钟以上；用 `--index-url https://pypi.tuna.tsinghua.edu.cn/simple` 秒装。
另需 `asyncpg` + `pgvector` 两个包（`cognee[postgres]` 的内容）。

**结论**：POC 全绿 → 按 §8.2 接入，但**默认实现仍是纯 Postgres**（见 §3 D3）。理由：POC 证明的是"能接"，
而 `forget()` 不可用、检索层不可用、schema 隔离不生效这三条说明**框架的公开 API 只覆盖「写」**，
读与删都要伸进内部适配器。为了不让「换框架」变成「换供应商绑定」，D3 落成
**`RelationshipGraph` 端口 + 两个适配器**：默认 `SqlRelationshipGraph`（Postgres，零外部依赖、可测试、可回滚），
`CogneeRelationshipGraph` 作为 `graph` extra 的可选实现，用同一套端口契约测试跑两遍。
这样用户要的「用成熟框架降试错成本」拿到了，同时"框架坏了能不能退"这个问题在架构上被回答掉了。

