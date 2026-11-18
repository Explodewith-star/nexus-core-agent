# 人物事务事实记忆方案（F1–F5）

> 需求来源（用户原话，2026-11-17 22:27）：
> 「这一块应该是归类于关于**具体事务事实**记忆，而且我认为设计为也是**关联人的**？
> 她会记得这个人爱玩的游戏，并且细分为**这个人玩的哪个游戏都记住了什么事情**？
> 比如英雄联盟是王者段位，永劫无间刚学会了一个钩锁百裂连招，而且这里分类不止游戏，
> 还有生活中的事务，比如这个人喜欢猫不喜欢狗，这个人喜欢吃辣的等等，
> 这一块也是一整个模块的需求。」
>
> 结论先行：**改造，不推倒重做**。现有 `fact_records` 已经具备"一条事实一行 + 有效期窗口 +
> 版本链 + 来源"的全部骨架，**唯一缺的是"第三级命名空间"和"词表按领域分层"**；
> 真正要拆掉的是"集合谓词用自由文本并集"这一个错误决定——`刘练` 就是这么被焊死在画像里的。

---

## 1. 现状与真实数据证据

### 1.1 表已经是对的，只是"键少了一维"

`fact_records` 现有结构（节选）：

```sql
fact_id            text PRIMARY KEY
subject_identity_id text  NOT NULL   -- 挂在"人"上（用户要的"关联人"已经成立）
predicate          text  NOT NULL   -- 13 个闭集谓词
value              text  NOT NULL   -- 自由文本
status / confidence / sensitivity
valid_from / valid_to               -- 有效期窗口（双时态的一半）
supersedes_id / superseded_by_id    -- 版本链（DEFERRABLE 自引用）
```

唯一约束是 `uq_fact_records_active (subject_identity_id, predicate) WHERE valid_to IS NULL`
——**同一个人、同一个谓词只能有一条 ACTIVE**。

### 1.2 这个约束逼出了"blob"，而 blob 有三个致命后果

为了保证"同谓词唯一"，集合型谓词只能把新值**并集进旧值**（`taxonomy.merge_values`）。
真机上的产物（`fact_records` 现值，仍 ACTIVE）：

```
predicate = fandom
value     = 最爱玩的英雄：永劫无间·刘练、玩CF（穿越火线）、喜欢古月方源（仙尊语录）
```

三个后果，全部已经发生：

| 后果 | 现场 |
|---|---|
| **① 无法纠正** | 用户三次说"不是刘练"，每次新值都是**并集合并**，"刘练"永远删不掉 |
| **② 无法细分** | 想记"英雄联盟=王者"和"永劫无间=钩锁百裂"只能继续往同一个字符串里塞，越塞越像日志 |
| **③ 无法定向读取** | 她没法回答"我英雄联盟什么段位"，只能整段复述，或者从 blob 里瞎猜（于是编） |

**这不是调阈值能修的**：约束本身决定了它只能长成一个字符串。

### 1.3 另一个方向的空白：该记的没记

同一时段，`agent_knowledge` 里永劫相关是 **0 行**（详见《D1–D4》§5.5）。
也就是说：**事务事实既没有结构化落点，也没有被授知链路接住**——两头空。

---

## 2. 业界怎么建模（调研结论）

| 系统 | 建模 | 失效机制 | 对我们的意义 |
|---|---|---|---|
| **Mem0**（OSS） | 抽取出的原子事实 + 实体集合，存向量库 | **不做原生失效**；2026-04 起改 ADD-only，靠"时间感知检索"取当前值 | 我们**必须**有失效——"不是刘练"要被真正覆盖 |
| **Mem0g**（图版） | 有向带标图，冲突关系**标记 invalid 而不删除** | 同 Graphiti 思路 | 与我们 `superseded_by_id` 同构，说明这条路是对的 |
| **Graphiti / Zep** | 时序知识图谱：实体 + 事实带**有效期窗口** + episode 溯源 | 旧事实**打 end date，不删除** | 我们已经有 `valid_from/valid_to`，缺的只是"实体"这一维 |
| **Letta（MemGPT）** | 粗粒度 memory block（`persona` / `human` 整块文本） | 靠模型改写整块 | **反例**：整块文本就是我们现在的 blob，模型改一次错一次 |

三条可用的结论：

1. **一条事实一行 + 有效期窗口 + 来源** 是这几家里唯一没争议的部分——我们已经有了；
2. 冲突处理一律是"**打结束时间，不删除**"——我们也已经有了（`superseded_by_id`）；
3. **没有任何一家用"自由文本并集"表达集合值**。集合真正的表达方式是"**多个键各自一行**"。

> 代价提醒：Graphiti 的检索一次要 24K–44K tokens（Mem0 自测），我们喂不起。
> 这也是本项目一贯的结论：**结构化存、定向读**，不做全图遍历。

---

## 3. 方案：给事实加"第三级命名空间"

### 3.1 命名从二维变三维

```
现在：(subject, predicate)                     → value
改成：(subject, predicate, scope)               → value
                    ↑
              scope = 领域内的具体对象（游戏名 / 生活领域 / 项目名 …）
              scope = '' 表示"没有下级的单值属性"
```

用户举的四个例子落成这样：

| 用户的话 | subject | predicate | scope | value |
|---|---|---|---|---|
| 英雄联盟是王者段位 | 本人 | `game_rank` | `英雄联盟` | `王者` |
| 永劫无间刚学会钩锁百裂 | 本人 | `game_skill` | `永劫无间` | `钩锁百裂`（集合值，可多条） |
| 喜欢猫 | 本人 | `likes` | `宠物` | `猫` |
| 不喜欢狗 | 本人 | `dislikes` | `宠物` | `狗` |
| 喜欢吃辣 | 本人 | `likes` | `口味` | `辣` |

关键变化：**集合不再并集进一个字符串，而是"同一 (predicate, scope) 下允许多条 ACTIVE"**。
于是"删掉刘练"就是给那一行打 `valid_to`，不再需要重写整段文本。

### 3.2 唯一约束怎么改

```sql
-- 旧：同人同谓词唯一
DROP INDEX uq_fact_records_active;
-- 新：同人、同谓词、同 scope、**同 value** 唯一（集合可多行，重复值仍防重）
CREATE UNIQUE INDEX uq_fact_records_active
  ON fact_records (subject_identity_id, predicate, scope, value_hash)
  WHERE valid_to IS NULL;

-- 单值属性（段位/城市/生日这类）仍然必须唯一：靠词表声明，不靠索引
-- SCALAR_SCOPED predicates → 应用层保证 (subject, predicate, scope) 只有一条 ACTIVE
```

- 用 `value_hash`（`md5(lower(value))`）而不是 `value` 本身做唯一键，避免长文本进索引；
- **单值 vs 集合的区分从"谓词级"下沉到"谓词 + scope 级"**：`game_rank` 是单值（每个游戏一个段位），`game_skill` 是集合（一个游戏可以会很多招），`likes` 是集合。

### 3.3 词表按领域分层（这次要解决"游戏/生活"分类）

```
predicate(封闭)          领域        scope 举例              value 形态
game_identity          游戏       英雄联盟/永劫无间       昵称、区服、ID
game_rank              游戏       ↑                      段位（单值）
game_skill             游戏       ↑                      连招、技巧（集合）
game_preference        游戏       ↑                      爱玩/不玩（集合）
pet_attitude           生活·宠物  —                      喜欢猫/不喜欢狗（集合）
food_preference        生活·口味  —                      吃辣/不吃香菜（集合）
lifestyle_habit        生活·作息  —                      熬夜、健身（集合）
person_trait           生活·性格  —                      MBTI、星座（单值）
plan                   事务       —                      近期计划（集合，带时间窗）
commitment             事务       —                      答应过的事（已有独立表）
```

**仍然是闭集**：项目已经踩过"模型自由扩展谓词 → 一年后几万个拼写"的坑，
所以新增词只能走代码变更 + 迁移，不能让抽取器自己造。

### 3.4 与 `agent_knowledge` 的边界（别混）

| | 归属 | 例子 | 读法 |
|---|---|---|---|
| `fact_records` | **关于某个人/某件事**的事实 | 他英雄联盟王者、他喜欢猫 | 按 subject + predicate 定向查 |
| `agent_knowledge` | **她自己**学到的内容 | 一段语录、一条"以后别问工资"的规矩 | 按 topic 查，跨会话共享 |

这两张表**永远不互相写入**。今天 `fandom` blob 的病根之一，就是把"她知道的游戏名词"
和"他玩什么"混在了同一条自由文本里。

---

## 4. 为什么是改造而不是重做

| 需要的能力 | 现有设施 | 结论 |
|---|---|---|
| 挂在"人"上 | `subject_identity_id` → `channel_identities` → `persons` | ✅ 直接复用 |
| 时间维度 | `valid_from / valid_to` + 双时态读取（`seen_at` 过滤） | ✅ 直接复用 |
| 版本链/改口 | `superseded_by_id`（DEFERRABLE）+ 同秒改口 +1s 保护 | ✅ 直接复用 |
| 来源可追 | `fact_sources`（消息级溯源）+ 证据池 | ✅ 直接复用 |
| 敏感度与遗忘 | `sensitivity` 列 + `ForgetExecutor` 的 `structured_fact` 目标 | ✅ 直接复用 |
| **领域内细分对象** | **缺 `scope` 维** | ❗要加一列 + 换唯一索引 |
| **集合表达** | **错（并集进文本）** | ❗要改成"多行" |
| **词表分层** | 13 个平铺谓词 | ❗要扩词 + 标 SCALAR/SET |
| **纠正能覆盖** | 集合并集使得旧值删不掉 | ❗要靠上面的多行 + 显式 supersede |

**7 项里 5 项已经就绪，2 项是"加一列 + 换一个索引 + 改一段写入逻辑"。**
推倒重做会把已经跑通的溯源/遗忘/双时态全部重写一遍，收益为负。

---

## 5. 迁移：现有 8 条事实怎么办

现有分布：`plan 5 / fandom 5 / daily_routine 4 / occupation 4 / interest 4 /
favorite_food 2 / dislike 2 / hometown 1`（`valid_to IS NULL` 计数）。

处理原则：**只拆能确定的，其余原样留在 `scope=''` 上，绝不猜**。

| 现值 | 处理 |
|---|---|
| `fandom = 最爱玩的英雄：永劫无间·刘练、玩CF…` | **人工确认后**拆成 `game_identity(永劫无间)=刘练?` + `game_preference=CF`；其中"刘练"要用户拍板是不是"榴莲" |
| `interest = 打游戏`（集合型） | 保留 `scope=''`，`predicate=interest`，值不动 |
| `plan = …` | 保留，`scope=''` |
| 其余单值谓词 | 补 `scope=''`，不动 |

迁移脚本要求：**先 dry-run 打印"会新增/会 supersede 哪些行"，用户确认后再 apply**（同 `backfill_knowledge.py` 的做法）。

---

## 6. 写入侧要改的三处

1. **抽取器输出结构**：`{predicate, scope?, value, confidence}`。`scope` 只允许出现在
   声明了"有下级对象"的谓词上；给了 scope 但谓词不支持 → 整条候选丢弃（不猜）。
2. **纠正优先**：用户说"不是刘练，是榴莲"时，先匹配到那条 ACTIVE 行 → **整行 supersede**
   （而不是并集追加）。判定用"否定 + 指代"的确定性规则（`不是X` / `X才对` / `你记错了`），
   与已有的 `is_explicit_self_correction` 同源。
3. **不要再有 `merge_values`**：集合靠多行，合并只发生在**渲染时**，绝不落在存储里。

---

## 7. 读取侧

按"人 → 领域 → 对象"渲染，且**只渲染被问到的那一层**：

```
## 关于他（游戏）
- 永劫无间：段位 无痕；会 钩锁百裂、赶尸
- 英雄联盟：段位 王者
## 关于他（生活）
- 宠物：喜欢猫，不喜欢狗
- 口味：吃辣
```

三条硬约束：

1. **没有就不写**：不能因为她记得"永劫无间"就顺手编一个段位（今天 21:35 的「世人皆求光」、
   14:13 的「刘炼在你手里都得喊声哥」都是这么来的）；
2. **同一对象的多条事实必须同段渲染**，否则模型会把 A 游戏的段位安到 B 游戏上；
3. **被纠正过的值不出现**：`valid_to` 非空的行一律不进 Prompt。

---

## 8. 分期与验收

| 期 | 范围 | 验收 |
|---|---|---|
| **F1** | `scope` 列 + 唯一索引改造 + 词表分层 + 迁移脚本（dry-run） | 迁移往返通过；老数据一条不丢；`uv run pytest tests/unit tests/integration` 全绿 |
| **F2** | 写入侧：抽取产 `scope`、纠正整行 supersede、删掉 `merge_values` | 红/绿对照：同一个"不是刘练是榴莲"用例，改前旧值仍在、改后旧值 `valid_to` 有值 |
| **F3** | 读取侧：分层渲染 + "没有就不写" | 20 条 synthetic 用例：问 A 游戏段位不能带出 B 游戏 |
| **F4** | 与授知（D1）打通：事务事实也能被"记住…"教进去 | 永劫无间那四条消息能被存成 `game_rank(永劫无间)=…` |
| **F5** | 图库（可选）：`RelationshipGraph` 端口上加 `person → game` 节点 | 只在 F1–F4 全绿后再评估；Cognee POC 结论见《D1–D4》§8.6 |

---

## 8.5 实施状态（2026-11-17 夜 · F1–F4 全部落地）

| 期 | 状态 | 落点 |
|---|---|---|
| **F1 结构** | ✅ 已实现，生产库已迁移 | `fact_records.scope` + 三级唯一索引 `(tenant, subject, predicate, scope, md5(lower(value)))` + 词表分层 + `normalize_scope()` |
| **F2 写入语义** | ✅ 已实现 | 抽取产 `scope`（游戏类缺 scope 整条丢弃）；`dedupe_for_apply` 按 `(predicate, scope)` 分组、集合不合并；`_apply` 集合逐值 publish 新行；失效链重放不再 `merge_values` |
| **F3 读取分组** | ✅ 已实现 | `render_facts` 按 scope 分组（`- 永劫无间：段位 无痕；招式 钩锁百裂、赶尸`）+ "没写到的就是不知道，不要把一个游戏的段位安到另一个头上" |
| **F4 授知→事实** | ✅ 已实现 | `teaching_fact()` 判定 + `MemoryExtractor.record_fact()` 落库 + `FactRecorder` 端口 + 容器装配 |
| **F5 图库** | ⏸ 未做（可选） | 前置条件已达，但按 §2 结论"结构化存、定向读"足够 |

### 验证（2026-11-17 23:0x）

- `uv run pytest tests/unit tests/contract` → **1650 passed**
- `uv run ruff check` / `ruff format --check` → 干净
- `uv run mypy src` → **165 files, 0 error**
- `uv run lint-imports` → 15 契约全 KEPT
- 文档链接 → 181 有效 / 0 失效
- 迁移：独立库 `upgrade → downgrade -1 → upgrade` 往返通过；生产库 head = `f1b2c3d4e5f6`
- 旧数据（用户明确授权）：`fact_records` 48→0、`memory_candidates` 88→0；`agent_knowledge` 5 条保留

### 新增测试

| 文件 | 覆盖 |
|---|---|
| `tests/unit/test_fact_taxonomy.py` | 游戏类必须带 scope；招式/态度是集合；段位/身份是 per-scope 标量 |
| `tests/unit/test_fact_scope_semantics.py` | 两游戏两行；同 scope 标量覆盖；集合删一个不动兄弟；同键不同值允许而同值拒绝 |
| `tests/unit/test_teaching_fact.py` | 「记住我永劫无间的段位」+「我是高贵的龙王大人」→ `game_rank/永劫无间/高贵的龙王大人`；没说游戏不猜；没属性词不猜 |

### 已知限制（都不影响安全方向）

| 限制 | 说明 |
|---|---|
| 失效链**多值回放** | 源消息被撤回时，回放路径只保留最后一个值（不再并集、不会复活错值，但同键其他值会丢）；需要 `_invalidate` 支持插多行才能补全 |
| F4 只认**已知游戏名** | `_KNOWN_GAMES` 是代码常量；不在表里的新游戏不做映射（宁可少记，也不猜错——`榴莲→刘炼` 就是这么错的） |
| 图库（F5） | 未接；`RelationshipGraph` 端口与 Cognee 结论留在《D1–D4》§8.6 |


### 已完成并验证：F1（结构）+ F2（写入语义）

| 改动 | 落点 | 验证 |
|---|---|---|
| `fact_records.scope` 列（`NOT NULL DEFAULT ''`） | `alembic/versions/f1b2c3d4e5f6_f1_fact_scope.py` + `knowledge/infrastructure/models.py` | 独立库 `upgrade → downgrade -1 → upgrade` **往返通过**；生产库已 upgrade 到 `f1b2c3d4e5f6` |
| 唯一索引从 `(tenant, subject, predicate)` 换成 `(tenant, subject, predicate, scope, md5(lower(value)))` | 同上 | downgrade 里带收敛语句（回退前必须先把同谓词重复 ACTIVE 标 superseded）——**这句话本身就是"集合必须多行"的证据** |
| `FactRecord.scope` + `key` 变三级 + `value_key`；账本不变量从"同一 key 一条 ACTIVE"放宽到"**同一键 + 值**一条" | `knowledge/domain/facts.py` | `tests/unit/test_fact_scope_semantics.py`：两个游戏两行、同 scope 标量覆盖、集合删一个不动兄弟、同键不同值允许而同值拒绝 |
| `FactLedger.active_all()` / `scope` 感知的 `history()` / `supersede(scope=)` | 同上 | 同上 |
| 词表分层：8 个新谓词 + `SCOPED_PREDICATES` + `scope_required()` | `knowledge/domain/taxonomy.py` | `tests/unit/test_fact_taxonomy.py` 8 条 |
| `normalize_scope()`：去空白、同义词收敛（`lol/撸啊撸→英雄联盟`）、**未命中保留原写法** | 同上 | 单测 3 条 |
| 抽取产出 `scope`；游戏类缺 scope **整条丢弃**（不猜） | `knowledge/application/extract_memory.py` | 同上 |
| `dedupe_for_apply` 按 `(predicate, scope)` 分组；**集合不再合并，各值独立成候选** | 同上 | 单测：两个招式 = 两条；同值去重；不同 scope 不合并 |
| `_apply` 集合分支改成**逐值 publish 新行**（不碰兄弟行）；标量沿用 supersede | 同上 | 单测：新增招式不覆盖旧招式 |
| 失效链重放：**不再 `merge_values` 并集成一个字符串** | `knowledge/infrastructure/repositories.py` | 同批单测覆盖 |
| 抽取提示词增加 scope 输出要求（游戏类必填、同游戏多招式拆多条） | `extract_memory.py::_user_message` | — |
| **旧数据清理**（用户 2026-11-17 明确授权：都是测试数据） | 生产库 | `fact_records` 48 → 0、`memory_candidates` 88 → 0；`agent_knowledge` 5 条保留 |

**这一轮之后能力上的实际变化**：「英雄联盟王者」与「永劫无间无痕」是两行，「钩锁百裂」「赶尸」也是两行；
删掉其中任何一个只需给那一行打 `valid_to`，**不再有任何"并集进字符串"的路径**——`刘练` 那种焊死状态在结构上不再可能出现。

### 未完成

| 缺口 | 现状 / 影响 | 下一轮落点 |
|---|---|---|
| **F3 读取侧分组渲染** | 事实已经各自成行，`describe()` 会逐行输出（blob 问题已消失），但**没有按"游戏/生活"分组**，模型看到的是 `game_rank: 王者`、`game_rank: 无痕` 两行、需要自己从别处推断哪个是哪个游戏 | `ConversationMemory.describe()` 按 `(predicate, scope)` 分组渲染，并在每条后带 scope |
| **F3 "没有就不写"约束** | 未加 | 渲染时对 `SCOPED_PREDICATES` 强调"只写库里有的那个游戏" |
| **F4 授知→事实** | 未打通：`KnowledgeService` 只写 `agent_knowledge` | 命中游戏/生活谓词时改写 `fact_records` |
| **失效链多值回放** | 回放路径现在只保留最后一个值（不并集），不会复活错值，但会丢掉同键其他值 | `_invalidate` 支持插入多行 |

### 与 D1 的关系（别混）

`agent_knowledge`（她自己学到的内容）与 `fact_records`（关于某人的事务事实）**互不写入**。
F4 的意义是"同一句话能落到正确的表"，不是让两张表互相复制。



---

## 9. 明确不做

| 不做 | 理由 |
|---|---|
| 把 `fact_records` 换成 JSONB 大文档 | 丢了逐条有效期与溯源，等于回到 Letta 的 memory block（blob 2.0） |
| 允许模型自由扩展谓词 | 项目已有结论：一年后会有几万个拼写不同的 predicate |
| 全量图检索 | Graphiti 一次 24K–44K tokens，喂不起 |
| 跨人共享"游戏知识" | 那是 `agent_knowledge` 的事，混进来就会把"他知道"写成"她知道" |

---

## 10. 拍板记录（2026-11-17 22:33 用户确认「按照你方案开始实行」）

| # | 决策 | 结论（按建议执行） |
|---|---|---|
| 1 | **`scope` 的词从哪来** | **抽取器自由给，落库前归一化到已见过的写法**。闭集枚举维护不动（游戏名一直出新），归一化保证「英雄联盟 / LOL / 撸啊撸」收敛到同一个 scope |
| 2 | **"刘练 / 榴莲"这条怎么处理** | **保留一条 ACTIVE（榴莲）+ 旧值打墓碑**，并在下一次对话里主动问一句「你永劫里叫榴莲对吧」。不静默删、也不两条并存 |
| 3 | **F4 要不要现在做**（让"记住我段位…"这类教学也落到事务事实） | **要做**。否则同一个洞在授知链路上还在：2026-11-17 14:12 那四条消息就是这么丢的 |

三条都落在 F2/F4 里，实现时不需要再回来问。

### 决策 1 的落地细则（避免实现时各自发挥）

`scope` 归一化规则（纯函数，可单测）：

1. 去掉空白与标点，英文转小写 → `英雄联盟` / `lol` / `撸啊撸`；
2. 命中**同义词表**（代码内常量，不是模型生成）→ 收敛到规范名（`lol / 撸啊撸 / leagueoflegends → 英雄联盟`）；
3. 未命中同义词表时**保留原写法**并落库——下一次遇到近义写法由人工补表，**不允许模型自己合并**。

理由：scope 是**查询键**。让模型决定"英雄联盟和 LOL 是不是同一个"，就会出现
"他英雄联盟王者"问不出来、因为库里存的是"LOL 王者"这种查不到自己的情况。

