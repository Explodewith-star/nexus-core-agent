# 全渠道智能会话 Agent 平台：开发进度追踪

> 文档性质：唯一进度事实来源（Single Source of Truth for progress）  
> 更新规则：每完成一项或新增欠账，必须更新本文件；不依赖对话记忆追溯  
> 最后更新：2026-11-03  
> 当前基线：**1117 个测试全绿（主仓 837 unit+contract / 144 integration / 3 live / 通道包 133），9 条分层契约 KEPT**  
> `gate.py --full` 自动跑 981（unit+contract+integration，不含 live，也不含通道包）；live 需手工 `uv run pytest -m live tests/integration/test_live_llm.py`；通道包在 `channels/wechat_desktop` 单独跑  
> **行为基线**：`uv run python scripts/eval_reply.py`（100 条语料，约 $0.01/次），报告对比 `tests/eval/baseline.json`  
> **下次继续请直接跳到 [§9 下次继续的入口](#9-下次继续的入口)**

---

## 1. 总体进度

| 阶段 | 目标 | 状态 | 完成度 |
|---|---|---|---|
| **P0** 工程基线 | 分层成为 CI 可执行规则 | ✅ 完成 | 100% |
| **P1** 首个垂直切片 | ReceiveCanonicalEvent 穿透四层 | ✅ 闭环（缺远程 CI，转 TD-6） | 100% |
| **P2** 世界状态 + 决策 | reducer + 自治预算 + 参与决策 | ✅ 完成 | 100% |
| **P3** 微信通道 | 只读 + dry 发送 | ✅ 采集/决策/生成/真实发送/还原窗口全链路打通 | 100% |
| **P4** 生成 + 证据 + 披露 | 决策→生成→门禁→响应 | ✅ 完成 | 100% |
| **P5** 记忆治理 + 检索 | 候选→验证→事实→召回→遗忘→证据绑定 | ✅ 完成 | 100% |
| **P6** 可观测 | Trace、成本核算、评估、Console | 🟡 成本/预算/trace 已通，**评估集已由 W1 补齐**；缺 span 与 Console | 65% |
| **P7** 官方通道 | 企微 / 微信客服 | 🟡 能力协商已完成 | 20% |

**全项目加权完成度：约 95%**（P0–P5 是绝大部分工作量，均已闭环；剩余集中在 P6 的 span/Console 与 P7 的企业认证）

**群聊行为（W 系列）**：W1 评估集 ✅ / W2 发送护栏 ✅ / W3 对谁说+分条 ✅ / W4 主动接话 ⏳（代码默认关闭）/ W5 消息聚合 ✅ / W6 人设与心智模型 ✅
—— 详见 [微信聊天功能开发清单](全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md)、
[心智模型设计方案](全渠道智能会话Agent平台_心智模型设计方案_M1-M6.md)

---

## 2. 已完成能力清单（可直接使用）

### P0 工程基线

```text
✅ pyproject（uv + ruff + mypy strict + pytest）
✅ .importlinter 9 条分层契约
✅ 契约 codegen + 漂移检查（scripts/gen_contracts.py）
✅ pre-commit 闸门（6 个 hook）
✅ 本地全量闸门 `scripts/gate.py`（7 步，约 8s；代替不可用的托管 CI）
✅ 配置 / 结构化日志 / Clock Port
✅ 6 条负向验证全部实际执行通过
✅ scripts/lint_imports.py（规避 Windows cp936 假失败）
```

### P1 垂直切片

```text
✅ 领域基类：Entity / AggregateRoot / DomainEvent / ValueObject / 错误体系
✅ 应用基类：Result / UnitOfWork Port / Clock Port
✅ Conversation 聚合（3 条不变量：幂等 / 序号单调 / 作用域一致）
✅ ReceiveEventHandler（事务边界 + 失败无残留）
✅ 4 张表 ORM + Alembic 首版迁移脚本
✅ 5 个 fixture 全部通过契约校验
✅ scripts/replay_fixtures.py（dry 模式验证通过）
```

### P2 世界状态与决策

```text
✅ ConversationState reducer（3 字段，hypothesis 证明幂等/可重放）
✅ AutonomyBudget（整数能量、整分钟回血、可重放）
✅ QuietHours（支持跨零点）
✅ ParticipationPolicy（6 级规则优先级 + 低信息量判定）
```

### P3 微信通道（独立包）

```text
✅ channels/wechat_desktop 独立包，与主仓库零耦合
✅ 只读增量游标 + 白名单 + 公众号过滤
✅ RawMessage → CanonicalEvent 确定性映射
✅ DrySender / HttpSink / StdoutSink
✅ **appmsg 解析（引用回复 57 / 拍一拍 62）**——ElementTree + 正则双路径
✅ RawMessage 携带 raw_content，quote/pat 映射为结构化 content_parts
✅ **出站消费 ResponseConsumer**（P3-R4）：consumer group + PEL 重试 + 幂等键 + 实例路由 + 过期跳过 + 毒丸 ACK
✅ 入站主线程 / 出站后台线程并行；Redis 不可用时只降级出站
✅ **自动回复桥接**：入站消息 → 决策 → 生成 → 门禁 → outbox，无需人工触发
✅ `sender.is_self` 随映射产出（此前恒为契约默认 False）
✅ 62 个测试；事件按仓库根 contracts/ 的 JSON Schema 校验通过
```

### P4 生成与门禁

```text
✅ ILlmProvider 抽象 + DeepSeekProvider（重试/退避/错误分类/缓存命中解析）
✅ Prompt 稳定前缀 + 变动后缀 + 指纹 + 易变标记保险丝
✅ ReplyGenerator（JSON 协议、沉默协议、句末截断）
✅ OutputPolicy（敏感性优先 / 无证据 block / 部分证据 redact）
✅ ReplyPipeline（决策→生成→门禁，sendable 唯一判据）
✅ CanonicalResponse 装配（返回契约模型，非裸 dict）
✅ PostponeReason 领域子集 + 契约超集 + 穷尽映射
✅ ProduceResponseHandler（P4-R1 接线：读 state/预算 → 决策 → 生成 → 门禁 → 落库 → Outbox）
✅ World State 与 AutonomyBudget 持久化（P4-R2：JSONB 快照 + UPSERT，重启可恢复）
✅ chat_actions 审计流（每次决策都记，含 no_reply，可回答"为什么没回"）
✅ `POST /internal/replies` 调试接口（可 curl 触发完整链路，`/health` 报告 llm_ready）
✅ 证据引用核验（P4-R4：`msg:<id>` 查库 + 会话归属校验，验不过降级为 unsupported）
✅ Outbox → Redis Streams 投递（P4-R6：进程内 relay + 优雅关停 + 失败指数退避）
✅ 自动回复桥接（`AutoReplyWorker`：扫 `messages` 找未决策消息，逐条走完整链路）
```

### P5 记忆治理（领域层 + 抽取/落库/画像注入 + 语义召回已通）

```text
✅ TrustLevel L0-L5（can_assert_fact / requires_review / never_fact 语义属性）
✅ MemoryCandidate（构造期不变量 + is_about_speaker / is_third_party_claim）
✅ MemoryValidator（6 条规则，源码与否定标记可配置）
✅ FactRecord / FactLedger（publish / supersede / retract，构造期校验唯一 ACTIVE）
✅ ForgetRequest + ForgetTarget（默认覆盖 7 处清理点，审计留痕不可删）
✅ 受控谓词词表（14 个，标量/集合两套语义）+ 隐私黑名单 + 打码（P5-R0）
✅ 身份解析（uuid5 确定性派生 channel_identities，不再有"先查再插"竞态）（P5-R1）
✅ MemoryCandidate 抽取用例（LLM → 解析 → 隐私过滤 → 验证 → 落库）（P5-R1）
✅ 事实落库与查询（fact_records 仓储，改口走 supersede，集合走并集）（P5-R4）
✅ 画像注入（describe 渲染成"称呼/城市/爱好…"拼进回复 Prompt）+ 回复落库后抽取（P5-R4）
✅ Embedding + pgvector 检索（`IEmbeddingProvider` 适配硅基流动 bge-m3）（P5-R2）
✅ Rerank 重排（`IRerankerProvider` 适配 bge-reranker-v2-m3）（P5-R3）
✅ 情节记忆：「更早的相关对话」注入 Prompt，补上滑出最近窗口的缺口（P5-R2/R3）
✅ 遗忘执行器（`POST /internal/forget`；事实/候选/向量三处物理删除 + 请求与审计留痕）（P5-R5）
✅ 会话内触发遗忘（说「忘掉我的城市」→ 先问 → 回「确认」才执行，模板回复不经模型）
✅ 陈述抽取与证据绑定（回复生成后抽「关于对方/本次对话」的断言 → 绑证据 → 删掉验不过的那句）（P5-R6/P4-R3/P4-R5）
```

**陈述核验的范围是实测改出来的（改这块之前先看）**

第一版把"具体数字、版本号、命令、错误码"也算成需要证据的陈述，实测直接压垮
可用性：让它写一条删除日志的 shell 命令，抽出 8 条陈述全部无据可依 → 整条回复
被拦。这类技术判断在本产品里**没有可查语料**（没有文档库），永远无法满足；
把闸门架在永远满足不了的地方等于把 Agent 变成哑巴。

现在只守一类：**模型替你"回忆"一件没发生过的事**（"你住在杭州""你上次说你在
做电商"）。它有明确依据来源——画像事实与会话历史，所以能核验、也真的会出错。

证据池由服务端构造，只放本轮真的喂给过模型的材料（最近对话 / 召回片段 / 画像
事实）。引用在池里本身就是一层核验；`msg` 引用仍查库核对会话归属（防跨会话引用）。

失败方向一律往"少拦"一侧：抽取失败/输出坏/模型编造正文里不存在的陈述 → 零 claims，
退回没有门禁的行为；一条验不过的陈述 → **删掉那句、其余照发**，只有一句都留不下
时才不发。

**会话内遗忘的三条设计取舍（改这块之前先看）**

1. **不自动执行**。删除不可逆，而意图识别有误判空间（「我忘了成都的地址」不是
   遗忘请求）。流程固定为「识别 → 落一条 `awaiting_confirmation` → 问 → 确认才删」。
2. **确认语不经模型**。让模型生成"要删吗"的问句，它可能在问句里自行判断删哪些、
   甚至在没人确认时就说"已经删好了"。这段文案是确定性模板，只带谓词标签、
   不带被删内容。
3. **确认判定也不用模型**。「确认/取消」是闭集短词，规则判定准确且零成本；
   交给模型只多一次调用和一个新的误判面。但**只认整句就是短词**——
   「确认一下明天开会时间」不算同意。

有效期默认 15 分钟：过期后回「确认」不执行，避免"三天后随口一句确认"把数据删掉。
确认态落库而不是放进程内存——否则进程重启后用户回「确认」会被当成普通消息。

**P5-R5 的三条硬规则（改这块之前先看）**

1. **物理删除，不是标记**。标 RETRACTED 的行仍可被检索到，等于没删。
   `forget_requests` 与 `audit_log` 是唯一保留的东西——它们证明"确实执行了"。
2. **向量索引必须按"被遗忘的值"一起清**。这是最容易漏、也最容易"以为做了"的一步：
   事实删了，但当初那句话的向量还在，语义召回照样把它捞回来。实测（9.2d）：
   遗忘前能召回「我上个月搬到成都了」，遗忘后只剩无关的那条。方向刻意选
   "宁可多删"——残留的代价远大于多删一句闲聊。
3. **未实现的子系统报 `not_applicable`，不能算成功**。`graph_projection` /
   `summary` / `cache` 目前不存在。算成成功会让审计说谎，将来真接入图谱投影时
   会以为历史请求已经清过了。同理，`completed_targets` 只记真正做完的。

**实现要点（改这块之前先看）**

- **谓词封闭**：模型不许自由扩展 predicate。词表在 `knowledge/domain/taxonomy.py`，
  自由扩展会让一年后出现几万个拼写不同的谓词，检索与聚合全废。
- **集合谓词只能"更新成并集"**：`uq_fact_records_active` 这条部分唯一索引规定
  「同一 (subject, predicate) 至多一条 ACTIVE」，所以"他又多了一个爱好"不能插第二行。
- **一次观察内先按谓词收敛**：标量取置信度最高的一条（两条冲突值本身有歧义，
  全留还会让第二次 supersede 撞上同一时间戳），集合先并成一条（否则同一条消息
  产出"被取代的旧并集 + 新并集"两行）。
- **落库顺序不能反**：`memory_candidates.resulting_fact_id` 是外键指向 `fact_records`，
  必须先写事实再写候选，反过来直接 `ForeignKeyViolation`（与"新会话先 save
  conversation 再 add message"同源，内存替身测试抓不到）。
- **隐私：值敏感才拒绝整条，原文只打码**。一句话里顺带提了手机号不该连带丢掉
  "我喜欢摄影"，但手机号绝不能写进 `text_snippet`。
- **V1 只抽"说话人说自己"**：第三人称是 L4，需人工审核，抽取器把主语锁死成说话人。
- **同秒改口**：微信 `create_time` 只到秒，新旧事实 `valid_from` 可能相同，
  而领域层要求有效期非零长，所以 supersede 时把生效时间推到旧事实 +1 秒。

### P5 未完成项

无。P5 全部欠账已闭合。

### P6 已完成 / 未完成

```text
✅ 成本聚合与月度预算告警（GET /internal/stats + worker 预算闸）（P6-R3）
✅ 按 message_id 串联 事件 → 消息 → 决策 → 投递（GET /internal/trace/{id}）（P6-R6）
```

| 编号 | 欠账 | 阻塞原因 |
|---|---|---|
| **P6-R1** | 用例层 span（Tracer 已实现 Noop/InMemory/OTel，但还没接进容器） | 无阻塞，可开始 |
| **P6-R2** | OTLP exporter 实际接入验证 | 需装 `opentelemetry-sdk`（可选依赖） |
| **P6-R4** | 评估集与回归对比（改 Prompt 前后效果） | 无阻塞，可开始 |
| **P6-R5** | Web Console | 前端工作量，优先级最低 |

### P6 可观测（追踪层已完成）

```text
✅ Tracer / Span Port（shared/application/tracing.py），应用层不依赖 OTel SDK
✅ NoopTracer / InMemoryTracer / OtelTracer 三种实现
✅ configure_tracing：SDK 缺失时自动降级 Noop 并警告，不崩溃
✅ ModelPricing（微美元/百万 token 整数计价，先累加后舍入）
✅ is_peak_hour（北京时间工作日 9-12 / 14-18，高峰价 ×2）
✅ TracedLlmProvider（零改动装饰器，span 带 token/缓存命中率/成本）
✅ 错误原样透传，追踪层不改变语义
```

**可观测性已验证的经济指标**：每次 LLM 调用都会记录
`llm.cache_hit_ratio` 与 `llm.cost_micro_usd`——这是"Prompt 前缀是否真的稳定"
与"实际花了多少钱"的客观依据。

### P6 未完成项

| 编号 | 欠账 | 阻塞原因 |
|---|---|---|
| **P6-R1** | 用例层 span（ReceiveEventHandler / ReplyPipeline 包装） | 需 P4-R1 接线 |
| **P6-R2** | OTLP / Console exporter 实际接入验证 | 需安装 `opentelemetry-sdk`（可选依赖） |
| **P6-R3** | 成本聚合与月度预算告警（DR-004 §4.3） | 需数据库 |
| **P6-R4** | 评估集与回归对比（修改 Prompt 前后效果） | 需 P5 检索 |
| **P6-R5** | Web Console（trace 查看、配置、白名单） | 需 P4-R1 |
| **P6-R6** | 按 `trace_id` 串联事件 → 决策 → 生成 → 发送 | 需 P4-R1 |

### P7 能力协商（已完成部分）

```text
✅ ChannelCapabilities（PresentationCapabilities + DeliverySemantics 分层）
✅ ChannelNegotiator.negotiate（格式降级 / 截断 / 主动拒绝 / 时间窗口）
✅ 5 个渠道预设：桌面 / 公众号 / 微信客服 / 企微 / Web
✅ passive_ack_window 由协商产生（闭合 P4-R7）
✅ 平台策略优先于渠道时序（postpone 覆盖 capability timing）
```

**关键预设差异**

| 渠道 | 被动窗口 | 回复窗口 | 重试 | 前台 |
|---|---|---|---|---|
| 桌面微信 | — | — | ❌ | ✅ |
| 公众号 | **5 秒** | — | ✅ | — |
| 微信客服 | — | **48 小时** | ✅ | — |
| 企微应用 | — | — | ✅ | — |

### P7 未完成项

| 编号 | 欠账 | 阻塞原因 |
|---|---|---|
| **P7-R1** | 企业微信自建应用适配器（回调验签 + 主动消息） | 需企业认证 |
| **P7-R2** | 微信客服适配器（48h 窗口 + 客服消息） | 需企业认证 |
| **P7-R3** | 公众号适配器（被动应答 + 异步补发） | 需认证服务号 |
| **P7-R4** | 能力声明从适配器上报到平台（当前为静态预设） | 需 P4-R1 |
| **P7-R5** | 多实例通道注册与健康检查 | 需 P4-R6 |

---

## 3. P4 未完成项（欠账清单）

> 编号格式 `P4-Rx`，后续提交信息与文档引用统一使用此编号。

| 编号 | 欠账 | 当前状态 | 阻塞原因 | 恢复条件 |
|---|---|---|---|---|
| **P4-R1** | `ReplyPipeline` 接入用例层：读取 World State → 决策 → 生成 → 更新 state → 写 Outbox | ✅ **已闭合**（`ProduceResponseHandler`，9 单元 + 8 集成） | — | — |
| **P4-R2** | `AutonomyBudget` 持久化（当前仅内存值对象） | ✅ **已闭合**（随 R1 落地：`autonomy_budgets` UPSERT，重启可恢复） | — | — |
| **P4-R3** | 模型输出的陈述 → `Claim` 自动抽取与证据绑定 | 未开始 | 需检索层产出 evidence_refs | P5 检索完成 |
| **P4-R4** | `evidence_refs` 解析与校验（指向 Message / DocumentEvidence 是否真实存在） | ✅ **已闭合**（`verify_claims` + `SqlEvidenceRepository`，9 单元测试） | — | — |
| **P4-R5** | `REDACT` 后续处理：删除被标记陈述后重新生成或直接发送 | 未开始 | 无调用方（需 R1） | R1 完成 |
| **P4-R6** | `CanonicalResponse` 投递链路：Outbox → Redis Streams → 通道 | ✅ **已闭合**（relay 进程内接线，6 集成 + 4 单元） | — | P3-R4 已解锁 |
| **P4-R7** | interface 层注入 `passive_ack_window`（渠道能力协商） | ✅ **已闭合** | — | 由 `ChannelNegotiator` 产生，领域枚举不含该值 |
| **P4-R8** | 模型用量汇总到成本表（`audit.model_calls` 已有数据，未聚合） | ✅ **已闭合**（`cost_micro_usd` 按 `ModelPricing` 计算 + 汇总进 `chat_actions`） | — | — |
| **P4-R9** | 端到端：真实 LLM 调用 → 生成 → 门禁 → 序列化 | ✅ **已闭合**（`-m live` 标记，3 条测试，不进自动闸门） | — | — |
| **P4-R10** | **对话历史装配**：`ProduceResponseCommand.recent_messages` 之前恒为 `""`，Agent 看不到上一句，带指代的问题（"那要是清完还满呢"）只能靠猜 | ✅ **已闭合**（`ConversationHistoryQuery` + `render_history`，元组游标定序） | — | — |
| **P4-R11** | **人设不分私聊/群聊**：`DEFAULT_RULES` 写死"你在群聊里答疑，只回答与工作、技术相关的具体问题"，私聊里打招呼（"晚上好啊"）会被模型判为寒暄而拒答，表现为"装死" | ✅ **已闭合**（`GROUP_RULES` / `DIRECT_RULES` + `rules_for(kind)`） | — | — |
| **P4-R12** | **`max_chars` 无配置项**：恒定走默认 200。实测回复 191/198 字，两次撞线被截断 | ✅ **已闭合**（`NEXUS_AUTO_REPLY_MAX_CHARS`，默认 400） | — | — |
| **P4-R13** | **`reason_code` 被塞入模型自由文本**：形如 `model_suppressed:纯寒暄，无工作技术内容，不值得回复`，无法 `GROUP BY`、长度不可控 | ✅ **已闭合**（审计码只留机器码；模型原话进新列 `chat_actions.model_reason`） | — | — |

### P4-R1 落地说明（已完成）

实现：`application/produce_response.py` + 三个新 Port + 三个 SQL 仓储。

```text
1. states.load()  → ConversationState（行缺失用空状态，不报错）
2. budgets.get()  → AutonomyBudget（缺失用 .full() 初始化，budget_created=True）
3. ReplyPipeline.run()
4. 仅当 sendable：
   a. budgets.save(budget.spend(cost))       ← UPSERT，重启可恢复
   b. states.save(reduce(state, AgentActed)) ← 只更新 state 列，不动 version
   c. outbox.add("response.ready", CanonicalResponse)
5. 无论 sendable 与否：actions.record(kind=reply|no_reply, reason_code)
6. 单事务；任一步失败则预算/状态/审计/outbox 全部回滚
```

关键取舍（与原始拆解的差异）：

| 点 | 原计划 | 实际 | 原因 |
|---|---|---|---|
| 扣预算时机 | 决策后 | **生成成功且可发送后** | 生成失败没有发言，扣能量会让 Agent 因上游故障逐渐哑掉 |
| 沉默是否写 Outbox | 否 | 否（保持一致） | 下游只关心"要发什么"，沉默是本地审计事实 |
| 模型沉默的审计码 | 与规则拒绝同 | `model_suppressed:<reason>` | 两者在审计上必须可区分：一个是策略拦的，一个是模型自己不想说 |
| 新建预算的 `tenant_id` | 未提及 | 由 command 显式传入 | 预算行有 NOT NULL 约束，且要与会话作用域一致 |

遗留：`ParticipationSignal` 仍由调用方构造（微信适配器尚未产出它，属 P3-R4 范畴）。

### P4-R4 落地说明（已完成）

**问题**：`Claim.verification` 完全由调用方填写，`OutputPolicy` 只看这个枚举和
`evidence_refs` 是否非空，**从不查库**。所以 `{"verification":"supported",
"evidence_refs":["msg:FAKE-999"]}` 能让编造的内容通过门禁。实测确认：
`sendable=true`，而 `messages` 表里那条消息 **0 条记录**。

**修法**：应用层在调 `ReplyPipeline` 之前核验引用，验不过的 claim 降级为
`UNSUPPORTED`，由既有门禁拦下。领域层保持纯函数不碰库。

**引用格式**（带类型前缀，解析即校验）：

```text
msg:<message_id>     查 messages 表，且必须属于当前 conversation_id
fact:<fact_id>       P5 接入前一律视为不存在
doc:<document_id>    P5 接入前一律视为不存在
```

**三个行为决策**（已确认）：

| 决策 | 选择 | 理由 |
|---|---|---|
| 验不过怎么办 | **降级**而非 400 | 不可信 claim 是运行期常态（模型会编），不是调用方编程错误；降级复用同一条门禁路径，规则只有一处 |
| 会话归属 | **严格校验** | `messages.message_id` 虽是全局主键，但允许跨会话引用等于开了信息泄露口子 |
| 未接入类型 | 视为不存在 | 不假装 ``fact`` 存在，也不查不存在的表 |

**降级原因对外可见**：响应新增 `evidence_downgrades` 字段，形如
`c1: 证据不存在或不属于本会话: msg:xxx:FAKE-999`。

**实测双向验证**：

| 场景 | `sendable` | `evidence_downgrades` |
|---|---|---|
| 伪造 `msg:FAKE-999` | ❌ False | `c1: 证据不存在或不属于本会话: ...` |
| 真实 `msg:h2`（库中存在） | ✅ True | `[]` |

**运行时行为变化（需知晓）**：此前 `conversations.state` 永远写 `{}`，`last_agent_action` 恒为空，
`ParticipationPolicy._in_cooldown` **从未生效过**。P4-R1 之后该字段真正持久化，
连续消息会进入冷却期（默认 8 秒），群聊主动发言频率将明显低于此前测试表现。
这是设计意图而非回归——但接入微信时必须观察真实表现，8 秒对群聊可能偏长。

### 验证手册（P4-R1 之后）

**全量闸门（一条命令）**

```powershell
uv run python scripts/gate.py --full      # 7 步约 8 秒，含需要 Docker 的集成测试
```

**起服务并 curl**

```powershell
uv run uvicorn nexus.bootstrap.api:create_app --factory --host 127.0.0.1 --port 8000
curl http://127.0.0.1:8000/health         # llm_ready=false 表示没配 key
```

```powershell
# 群聊闲聊（不指向 Agent）→ 200，sendable=false，model_calls=0
curl -X POST http://127.0.0.1:8000/internal/replies `
  -H "Content-Type: application/json" `
  -d '{\"conversation_id\":\"demo\",\"message_id\":\"m1\",\"text\":\"今天中午吃啥\",\"signal\":{\"interest_score\":0.05}}'

# @ 它问技术问题 → 200，sendable=true，reply_text 是模型生成的话
curl -X POST http://127.0.0.1:8000/internal/replies `
  -H "Content-Type: application/json" `
  -d '{\"conversation_id\":\"demo\",\"message_id\":\"m2\",\"text\":\"磁盘满了怎么排查\",\"signal\":{\"mentioned\":true}}'

# 模型编造、无证据 → 200，sendable=false，blocked_reasons=[unsupported_claims]
curl -X POST http://127.0.0.1:8000/internal/replies `
  -H "Content-Type: application/json" `
  -d '{\"conversation_id\":\"demo\",\"message_id\":\"m3\",\"text\":\"什么时候满的\",\"signal\":{\"mentioned\":true},\"claims\":[{\"claim_id\":\"c1\",\"text\":\"两小时前满了\",\"verification\":\"unsupported\"}]}'
```

响应里同时有人看的摘要（`sendable` / `reply_text` / `blocked_reasons` / `audit_reason_code`）
和机读的完整 `CanonicalResponse`（`response` 字段）。

**直接查库**

```powershell
docker exec nexus-postgres psql -U nexus -d nexus `
  -c "SELECT kind, reason_code, occurred_at FROM chat_actions ORDER BY action_id DESC LIMIT 10;" `
  -c "SELECT aggregate_id, payload->>'action' FROM outbox;" `
  -c "SELECT conversation_id, energy FROM autonomy_budgets;"
```

**关键观察点**：`autonomy_budgets` 只在该说话时才有行；`chat_actions` 每次决策都有行；
`outbox` 只有 `sendable=true` 才有行。

---

## 4. P1 未完成项（第一阶段的 DB 验收）

| 编号 | 欠账 | 阻塞原因 |
|---|---|---|
| **P1-R1** | `alembic upgrade head` 实跑 + `downgrade` 回滚验证 | ✅ **已闭合**（0001→0002→0003 往返验证通过） |
| **P1-R2** | 8 条集成验收用例（幂等 / scope 回滚 / 乱序 / 失败注入 / fixture 回放） | ✅ **已闭合**（9 条全绿） |
| **P1-R3** | `POST /internal/events` 端到端（入库 + Outbox 各一条） | ✅ **已闭合** |
| **P1-R4** | Gitee 仓库建立 + 流水线首跑 | 🟡 **半数闭合**：仓库 `gitee.com/Leonx_niu/nexus-core-agent` 已建，首次提交 `acc874e` + 文档提交 `f3fa5a6` 已推送，全闸门本地通过。**流水线不可用** → 转 **TD-6**（Gitee Go 的 Python 上限 3.9 / 无 Docker，详见技术债表） |
| **P1-R5** | `pre-commit install` 实装 | ✅ **已闭合**（`.git/hooks/pre-commit` 已生成） |

### P1-R2 的 8 条用例清单（恢复后照此实现）

```text
1. F1 投递 → inbound_events 1 / messages 1 / outbox 1
2. F1 重复投递 → duplicate=true，三表行数不变
3. 不同 channel_instance_id + 相同 idempotency_key → 两条独立事件
4. 少字段事件 → 400，三表无写入
5. 作用域不一致 → 409，三表无写入
6. 乱序事件 → 入库成功、last_sequence 不变
7. 模拟 DB 写入失败 → 事务回滚，outbox 无残留
8. 5 个 fixture 顺序回放 → message_count 与输入条数一致
```

---

## 5. P3 未完成项

| 编号 | 欠账 | 阻塞原因 |
|---|---|---|
| **P3-R1** | UIA 真实发送（含锚点外置、版本自检、落库回读确认） | ✅ **已闭合**（2026-10-31 实测：文件传输助手，2.6s，落库确认通过） | — | — |
| **P3-R2** | 媒体下载（图片 / 语音）→ 供 ASR / 视觉使用 | 需微信环境 |
| **P3-R3** | `appmsg` 精细解析（引用回复 / 拍一拍） | ✅ 已实现（推导 + 双路径解析） | 结构来自 wechatauto 代码推导；待真实样本校准 fixture |
| **P3-R4** | 出站消费：订阅 CanonicalResponse 并调用 sender | ✅ **已闭合**（`ResponseConsumer`，10 测试） | — | — |
| **P3-R5** | 新消息自动触发回复生成 | ✅ **已闭合**（`AutoReplyWorker`，19 单测 + 7 集成） | — | — |
| **P3-R6** | **拟人节奏**：思考延迟 + 打字延迟 | ✅ **已闭合**（4~18s 随机 + 按字数模拟打字） | — | — |
| **P3-R7** | **发送后不还原被最小化的遮挡窗口**：`ensure_visible()` 会最小化 VS Code/Edge 等窗口让微信置前，但从未调 `release_foreground()`，用户窗口一直保持最小化 | ✅ **已闭合**（`restore_foreground` 开关 + `finally` 里还原，4 测试） | — | — |
| **P3-R5** | 新消息自动触发回复生成（否则只能手工 `POST /internal/replies`） | ✅ **已闭合**（`AutoReplyWorker`，15 单测 + 7 集成） | — | — |

### P3-R5 落地说明：自动回复桥接

**问题**：`/events` 只入库、`/internal/replies` 只被手工调用，中间没有东西连着。
通道把消息推上来之后，没有人去问"这条要不要回"。这是"有人 @ 它就自动回"
的最后一环。

**落点**：`application/auto_reply.py`，组合根在 lifespan 里以协程启动。

**为什么是扫表而不是在 `/events` 里顺手调用**

| 方案 | 问题 |
|---|---|
| `/events` 内同步调用 | 一次 LLM 3~8 秒，通道 `HttpSink` 必然超时；超时后通道重投 → 同一条消息生成两遍 |
| `asyncio.create_task` fire-and-forget | 进程重启就丢，且完全不可观察 |
| **扫 `messages` 表（采用）** | 消息本来就落库了，扫表就是最省事的可靠队列；进程重启后仍在（受 lookback 窗口约束） |

**"已处理"用什么标记**

复用 `chat_actions`，不新建表。那张表每次决策都写一条（**包括 `no_reply`**），
它本来就是"这条我想过没有"的审计流。复用它不会出现"审计说没想过、
队列说处理过了"的两份真相。实现是一条 `NOT EXISTS` 反连接，配合新加的
部分索引 `ix_chat_actions_target`（`WHERE target_message_id IS NOT NULL`）。

**三条必须守住的边界**

1. **排除自己发的消息**：`exclude_sender = NEXUS_AGENT_CHANNEL_USER_ID`。
   没有它，Agent 会把刚说出去的话当新问题再回一遍，无限循环。
   这也是该配置项为空时**拒绝启动 worker** 的原因——不是可选优化。
2. **只处理 lookback 窗口内的消息**（默认 300 秒）：否则一次启动会对着
   历史积压连发生成，既烧钱又是最典型的风控信号。
3. **一次只决定一条**（`batch_limit=1`）：多条回复同时涌向通道正是风控
   最敏感的节奏。决定完睡 `NEXUS_AUTO_REPLY_INTERVAL_SECONDS`（默认 3 秒）。

**信号从契约字段来，不读 `ext`**

契约明确写了 `ext` 仅供排障、核心逻辑不得依赖。因此：

| 信号 | 来源 |
|---|---|
| `text` | `content.parts` 里只有 `type == "text"` 的段（`quote` 是被引用者的话、`system` 是拍一拍，混进去会让模型答错对象） |
| `mentioned` | `content.mentions` 里 `channel_user_id == agent_id`。**`@所有人` 不算**——群里公告很频繁 |
| `replies_to_agent` | `content.parts` 里 `type == "quote"` 且 `quoted_sender_id == agent_id` |
| `is_direct_message` | `conversations.kind == "direct"` |

**失败方向**：生成失败（LLM 抛错）时 `chat_actions` 不写，消息保持 pending
等下一轮重试；超过 lookback 自然淘汰，不会无限重试也不会"三天前的消息
今天突然被回"。

**已知限制**：`recent_messages` / `memory` 目前传空字符串，上下文只有本条消息。
补齐属于 P5（记忆检索）与对话历史装配，不在本项范围内。

---

## 6. 已知技术债（不阻塞，但要记）

| 编号 | 技术债 | 影响 | 建议时机 |
|---|---|---|---|
| **TD-1** | `nexus/contracts` 生成物的类名难看（`Kind1` / `Mention1` / `OutboundPart1`） | 可读性差 | codegen 参数调优 |
| **TD-2** | ~~微信通道未处理 `appmsg` XML 结构~~ | ✅ 已解决（P3-R3） | — |
| **TD-3** | ~~`OutboxRelay` 未接线（类已完成，无调用方）~~ | ✅ 已解决（P4-R6） | — |
| ~~**TD-7**~~ | ~~`OutboxRelay._claim_batch` 用裸 `SELECT`，没有 `FOR UPDATE SKIP LOCKED`，多实例会重复投递~~ | ✅ **已闭合**（整批在一个事务里「加锁领取 → 投递 → 标记」，`SKIP LOCKED` 让并发实例各拿各的；新增并发测试） | — |
| ~~**TD-8**~~ | ~~集成测试与真实运行共用同一个库，用例只在开头 `TRUNCATE`，跑完残留 `outbox` 里的 `response.ready`~~ | ✅ **已闭合**（`scripts/db_clean.py` + `gate.py --full` 末尾的 `db cleanup` 步骤）。实测残留的 `conv-p4r1` 被 relay 发布、通道消费，dry 打印成 `[dry] -> conv-p4r1: 先清日志。` | 根治要独立测试库，现在是"跑完闸门库必定为空" |
| **TD-4** | 未实现 OTel 埋点 | 无跨服务 trace | P6 |
| **TD-5** | 成本记账只有原始数据，无聚合与告警 | 无法评估真实花费 | P4-R8 |
| **TD-6** | **托管 CI 不可用，已用本地闸门替代**。Gitee Go 的 `build@python` 插件仅支持 Python 2.7/3.6/3.7/3.8/3.9（CentOS 8.3 镜像），项目锁 3.12；且共享 runner 无 Docker，集成测试无法运行。**决策（2026-10-30）：删除 `.workflow/ci.yml`，改由 `scripts/gate.py` 承担「本地 CI」** | pre-commit 可被 `--no-verify` 绕过；`gate.py` 靠自觉执行，无强制力 | 出现第二名开发者 / 需要强制 PR 校验时，改用 GitHub Actions 镜像仓或自托管 runner |

### TD-6 详细调研结论（2026-10-30）

| 项 | 结论 | 依据 |
|---|---|---|
| 配置文件位置 | 仓库根 `.workflow/*.yml`，文件名无强制规则，可多个 | `help.gitee.com/gitee-go/get-started-in-3-steps` |
| 顶层字段 | `version / name / displayName / triggers / strategy / variables / stages` | `/gitee-go/pipeline/basic-config` |
| stage 嵌套 | `stages[]` 元素直接是 `name / displayName / strategy / trigger / executor / steps[]`，**没有 `stage:` 键**（文档示例的 `- stage:` 是笔误，以平台生成文件为准） | `gitee-go/spring-boot-maven-deploy-case:.workflow/pipeline-20221130.yml` |
| step 字段 | `step:` 必须是**插件 ID**（`build@python` / `build@maven` / `shell@agent` / `deploy@agent` …），不能自造名字；脚本用插件私有字段 `commands:`，不是 `script:` | `/gitee-go/pipeline/scheduling`、`/gitee-go/plugin/ci-build` |
| **Python 版本上限** | **2.7 / 3.6 / 3.7 / 3.8 / 3.9**，基础镜像 CentOS Linux 8.3.2011 | `/gitee-go/plugin/ci-build`（已实测抓取页面确认） |
| 自定义镜像 | 旧版 YAML **无 `image:` 字段**；新版「基于镜像的脚本执行」插件支持自定义 Docker 镜像，但属另一代产品，字段映射未验证 | `/enterprise/pipeline/plugin/image-script-run` |
| 启用方式 | **必须在网页「流水线」Tab 手动开通 + 新建流水线**；仅推 `.workflow/*.yml` 不会注册 Webhook | `/enterprise/pipeline/create`、`/enterprise/pipeline/source/trigger` |
| 免费额度 | 每仓库 200 分钟（永久）+ 个人每月 500 分钟；新版按核分 1000/月 | `/gitee-go/price`、`/enterprise/pipeline/billing` |
| 开通门槛 | 账号须绑手机号、仓库非空、有流水线权限 | `/gitee-go/get-started-in-3-steps` |

**不可行的根因**：本项目 `requires-python >= 3.12`，且唯一有验证价值的测试（17 条 schema 约束 + 9 条收事件 + 8 条 API 端到端）需要真实 PostgreSQL。Gitee Go 共享 runner 两条都不满足。

---

## 7. 环境相关事项

| 事项 | 状态 |
|---|---|
| **数据库已就绪** | PostgreSQL 17.11 @127.0.0.1:5433（Docker，healthy）+ Redis @6380 + pgvector 0.8.7 |
| 迁移状态 | `0001_init` → `0002` → `0003`，共 15 张表；downgrade 往返验证通过 |
| 启动命令 | `docker compose up -d`（Docker Desktop AutoStart=false，重启后需手动起） |
| Docker 出网 | DNS 污染严重，必须走镜像源 `docker.m.daocloud.io`（见 `daemon.json`） |
| 云服务器 4C4G 无法承载平台核心（DR-003） | 已记录；本地开发先行 |
| 本机 Python 3.14 为系统默认，项目锁 3.12（uv 管理） | 已处理 |
| Windows 需 `tzdata` 才能用 `ZoneInfo` | 已加入依赖 |
| Windows 重定向下 import-linter 假失败 | 已用 `scripts/lint_imports.py` 规避 |
| 云服务器 4C4G 无法承载平台核心（DR-003） | 已记录 |
| 云服务器 Docker 不可行（轻量无嵌套虚拟化） | 待用户确认实际环境 |

---

## 8. 变更记录

| 日期 | 变更 |
|---|---|
| 2026-10-30 | 建立本文件；P0/P2 完成；P1/P3/P4 部分完成；记录 9 项 P4 欠账、5 项 P1 欠账、4 项 P3 欠账、5 项技术债 |
| 2026-10-30 | P5 领域层完成（记忆候选/验证/事实版本/遗忘），记录 6 项 P5 欠账 |
| 2026-10-30 | P6 追踪层完成（Tracer Port / Pricing / TracedLlmProvider），记录 6 项 P6 欠账 |
| 2026-10-30 | 渠道能力协商完成，**闭合 P4-R7**；P7 前置完成 20%，记录 5 项 P7 欠账 |
| 2026-10-30 | **P3-R3 完成**（appmsg 引用/拍一拍解析，关闭 TD-2）；发现并修正契约缺口：`QuotePart.quoted_message_id` 改为可选（微信不提供原消息 ID） |
| 2026-10-30 | 数据库解封物料就绪：`docker-compose.yml`（PG17+pgvector / Redis）、`.env.example`、`scripts/wait_for_db.py`、`Dockerfile` |
| 2026-10-30 | **数据库就绪**；新建《数据库设计 v1》；迁移 0002/0003 落地 15 张表；**闭合 P1-R1**；17 条约束测试全绿；发现并修正自引用外键必须 DEFERRABLE 的设计缺陷 |
| 2026-10-30 | **闭合 P1-R2 / P1-R3 / P1-R5**：9 条验收用例 + 8 条接口端到端全绿；发现并修正 `ReceiveEventHandler` 消息先于会话插入导致外键失败的真实 bug；pre-commit 钩子已安装 |
| 2026-10-30 | **首次提交 `acc874e`**（162 文件 / 21774 行，P0+P1 全量）；解通 pre-commit 4 个连环坑：formatter 不固定 → CRLF → ruff 需 `--force-exclude` → 临时目录找不到 `pyproject.toml`。最终 `gen_contracts.py` 改为「`.codegen_tmp` 仓内生成 → 用仓库 ruff 配置格式化 → 归一 LF」，漂移检查连续 3 次 exit=0 |
| 2026-10-30 | **推送成功**（`main → origin/main`，`acc874e`）。调研 Gitee Go 后发现**托管 CI 对本项目不可行**：`build@python` 仅支持 ≤3.9、共享 runner 无 Docker、`step:` 必须为插件 ID。记入 **TD-6**，P1-R4 流水线部分转技术债 |
| 2026-10-30 | **决策：放弃托管 CI，改本地闸门**。删除 `.workflow/ci.yml`（语法与平台不符，留着会误导）；新增 **`scripts/gate.py`**——把 CI 的 7 步检查收敛为一条命令（ruff format / ruff check / 分层契约 / 契约漂移 / mypy / unit+contract / integration），实测 8s 全过。`--full` 才跑需要 Docker 的集成测试，与 pre-commit 形成「快速钩子 + 全量验收」两层防线 |
| 2026-10-30 | **闭合 P4-R1 + P4-R2**：新增 `ProduceResponseHandler`（P4-R1 接线）+ 三个新 Port（`ConversationState` / `AutonomyBudget` / `ChatAction`）+ 三个 SQL 仓储 + UoW 挂载。修正原计划的一处判断：扣预算移到「生成成功且可发送后」，避免上游 LLM 故障把 Agent 饿死。`model_suppressed:<reason>` 与规则拒绝的审计码分离。9 单元 + 8 集成（共 363 测试全绿）。mypy 抓到真实问题：unit/integration 同名测试模块冲突 → 集成版改名 `test_reply_persistence.py` |
| 2026-10-30 | **修复审计盲点**（端到端演示发现）：门禁拦截时 `chat_actions` 记成 `(no_reply, direct_mention)`——"决定回复却没回复"的自相矛盾记录。`reason_code` 补齐 `output_policy_blocked:<reasons>` 分支，2 条测试锁死 |
| 2026-10-30 | **新增 `POST /internal/replies`**：`ProduceResponseHandler` 接入组合根与 HTTP（此前无任何外部入口）。`build_container` 支持注入 `clock` / `llm` 供测试。`/health` 增加 `llm_ready`。请求体精简（人设可缺省），响应同时给人看摘要与机读完整 `CanonicalResponse`。10 条接口集成测试（含未配 key 的 503 兜底、非法枚举的 422 边界校验）。共 375 测试全绿 |
| 2026-10-30 | **修复 Prompt 正文丢失**（首次真实 LLM 调用发现）：`_instruction` 输出的是 `对方这条消息：{message_id}`——把消息 ID 当正文喂给模型，导致模型对所有消息都回答"没有具体问题可回答"。`GenerateReplyCommand` 增加 `message_text`，由 `ReplyPipeline` 从 `signal.text` 注入；无文本时给显式占位（图片/语音），不再塞 ID。2 条测试锁死。真实调用验证通过（MySQL 连接池问题的排查建议质量可用，1.7s） |
| 2026-10-30 | **新增 `.github/copilot-instructions.md`**：把散落的约束固化（领域层纯函数、生成物禁改、新增 Port 必须同步 fake、自引用外键 DEFERRABLE、Windows 编码与 commit 坑）。所有技术断言逐条核实 |
| 2026-10-30 | **闭合 P4-R6 + TD-3**：`OutboxRelay` 接入 FastAPI lifespan（进程内后台任务 + 优雅关停 + 可被 stop 提前唤醒）。`build_container` 装配 relay，`create_app(enable_relay=False)` 供测试。Redis 统一 `decode_responses=True`（否则消费端每次都要手动 decode）。relay 单批异常不退出（退出会让回复永久卡死）。6 集成 + 4 单元测试。新增 **TD-7**：`_claim_batch` 无 `SKIP LOCKED`，多实例会重复投递。实测端到端：curl 生成回复 → 1 秒内自动进 Redis Stream，`published_at` 与 `attempts` 符合预期 |
| 2026-10-30 | **踩坑记录**：PowerShell 5.1 的 `Get-Content -Raw` / `Set-Content -Encoding utf8` 用系统编码读写，会**毁掉 UTF-8 文件里的中文并加 BOM**。批量改文件必须用编辑工具或 .NET 的 `WriteAllText` + 无 BOM 编码 |
| 2026-10-30 | **契约变更**：`canonical-response.schema.json` 新增必填 `channel`（`channel_type` + `channel_instance_id`）。原因：出站响应此前无路由依据，同一 stream 上多个适配器实例会抢同一条响应。入站事件本就有 `channel`，出站补齐对称字段 |
| 2026-10-30 | **DR-007**：明确不引入 Kafka / 独立 MQ。Outbox 模式已把 MQ 降级为可替换传输层（Redis 挂了不丢数据、换 MQ 只改 `OutboxRelay`），并给出四条切换触发条件。**同时修正 Redis 配置**：`allkeys-lru` → `noeviction`（原配置会在内存压力下静默驱逐未消费消息与幂等键），上限 200MB → 512MB |
| 2026-10-30 | **发现测试隔离缺陷**：平台服务运行时 outbox relay 每秒扫描 `outbox` 表，与集成测试的 `TRUNCATE outbox` 竞争，导致"单独跑全过、`gate.py` 连跑偶发 1 failed"。已写入 `copilot-instructions.md`：跑集成测试前必须停服务 |
| 2026-10-30 | **闭合 P4-R9**：新增 `live` 标记与 `tests/integration/test_live_llm.py`（3 条，真实 DeepSeek 调用）。`gate.py` 用 `-m "integration and not live"` 排除，避免为不稳定且花钱的调用让自动闸门变红。断言的是契约不变量（非空、不超长、不漏协议外壳、不同问题不同回复、闲聊 0 次模型调用），不断言具体文案。实测通过，单次约 0.0001 美元。**顺带发现 `audit.model_calls.cost_micro_usd` 恒为 null**（P4-R8 未做，成本未计价） |
| 2026-10-30 | **P3-R1 可行性确认**（参考 fishDev 实现 + 只读自检）：新增 `preflight` 模块（vendor 导入 / 数据目录 / 数据库连接 / 自身账号 / **会话与消息真读** / 主窗口 / UIA 引擎）。实测：wechatauto `1.2.7.0+fishbot` 可用、密钥提取成功、读到 5 个会话与真实群聊消息、**wxid 自动获取无需手填**；唯一阻断项是微信客户端未启动（只影响发送）。补齐 vendor 的 6 个运行期依赖（pillow/numpy/pyperclip/pywin32/comtypes/uiautomation）。`SEND_BACKEND=uia` 时自检失败即拒启（DR-006 第 4 条） |
| 2026-10-30 | **解除与 fishDev 的活耦合**：把 `wechatauto` 复制进 `channels/wechat_desktop/vendor/`（878 KB / 37 个纯 .py），由本仓库维护。此前 `WECHATAUTO_PATH` 指向 fishDev 工作目录，对方改代码或移目录都会直接影响本通道。补齐 Apache-2.0 `LICENSE`（原目录缺，`__init__.py` 声称有但实际不存在）与 `THIRD_PARTY.md`（来源/版本/裁剪说明）。`vendor/` 已从 ruff 与 mypy 排除——第三方代码不按本仓库规范检查，也不得顺手修改 |
| 2026-10-30 | **解决发送重试冲突**：`SendResult` 新增 `retryable`。`ResponseConsumer` 遇到 `retryable=False`（已操作发送但数据库未确认）时 **ACK 掉而非重试**——UIA 本质是往当前窗口打字，此类失败重试会让用户收到两条相同消息。确定没发出的失败（窗口不可见 / 会话校验失败）仍留 PEL 重试。新增 1 条测试专门锁死这个语义 |
| 2026-10-30 | **收紧风控参数**（依据 `vendor/wechatauto/rhythm.py` 记录的 2026-09-21 真实风控事件）：`ParticipationConfig.cooldown_seconds` 8s → **20s**（原值比 fishDev calm 档的 6~14s 写动作间隔更激进）；通道新增 `rhythm` 配置默认 **calm**（写动作 6~14s 间隔、5 分钟内最多 3 次、跨进程落盘节流），以及 `send_verify` / `verify_target_chat` / `skip_when_fullscreen` 三项护栏开关。通道 README 新增《真实微信测试前的检查清单》：首次仅发「文件传输助手」、五项护栏、五个立即停止的观察指标、止损步骤 |
| 2026-10-31 | **P3-R1 真实发送实测通过**。首次尝试失败，护栏正确拦下（`目标会话校验失败：打不开目标会话`，`retryable=True`，库里 0 条）。定位根因：**微信 4.x 非最大化时大量控件不在 UIA 树里**——3840×2160 屏幕、窗口 1342×971 时 `back_to_chat_tab()` 返回 False、搜索按钮与搜索框都查不到；最大化后全部正常。修复：`foreground.ensure_maximized()`，发送前自动最大化（只动微信窗口，不用 vendor 的 `ensure_visible` 以免最小化用户其他程序）。同时修掉 `UiaSender.start()` 直接 `import wechatauto` 的 bug（未经 `load_wechatauto` 加入 sys.path，uia 模式一启动必挂）。第二次实测成功：2.6s、`消息已发送并确认`、数据库回读找到该消息。**⚠️ 本条把"窗口必须最大化"当成了根因，该结论已于同日被推翻，见下方「推翻错误归因：UIA 树不看窗口大小」一条** |
| 2026-10-30 | **闭合 P3-R4**：新增 `ResponseConsumer`（通道包）。consumer group 从 `nexus.events` 读 `response.ready` → 校验 `channel_instance_id` → 只拼 text 分段 → `DrySender` → ACK。**发送失败不 ACK**（留 PEL 下轮重试）；**幂等键在发送成功后才写**（重复骚扰比延迟更糟）；**毒丸消息必 ACK**（不能堵住链路）；过期响应跳过。入站主线程 + 出站后台线程。10 条测试（真实 Redis）。**实测全链路闭环**：curl → 决策 → 真实 LLM → 门禁 → outbox → Redis → 消费者 → `[dry]` 打印 → ACK |
| 2026-10-31 | **闭合 P3-R5：自动回复桥接**。此前 `/events` 只入库、`ProduceResponseHandler` 只能手工 `POST /internal/replies` 触发，中间没有任何东西连着——这是"有人 @ 它就自动回"的最后一环。新增 `application/auto_reply.py`：`AutoReplyWorker` 轮询 `messages` 表找未决策消息，逐条走「决策→生成→门禁→outbox」。**选扫表而非在 `/events` 里调用**：一次 LLM 3~8 秒，通道 `HttpSink` 必然超时并重投，同一条消息会生成两遍。**"已处理"复用 `chat_actions`**（每次决策都写，含 `no_reply`），配 `NOT EXISTS` 反连接 + 新部分索引 `ix_chat_actions_target`，不建新表也不会出现两份真相。三条硬边界：`exclude_sender` 排除 Agent 自己发的（否则自问自答，故该配置为空时拒绝启动 worker）、`lookback` 默认 300s（启动时不补历史积压）、`batch_limit=1` + 3s 间隔（多条回复同时涌向通道正是风控最敏感的节奏）。信号只读契约字段不读 `ext`：`@所有人` 不算指向、`quote` 段不进正文。顺带修掉通道 mapper 从未产出 `sender.is_self` 的契约缺口。15 单测 + 7 集成，实测 @ 消息 → 真实 UoW → outbox `response.ready` 闭环 |
| 2026-10-31 | **推翻错误归因：UIA 树不看窗口大小**。用户在 fishDev demo 里用小窗口就能发送，追查后发现自己上一轮把"最大化之后成功了"误当成因果。真相：微信 4.x 是 Qt 5.15 应用（`Qt51514QWindowIcon`），`QAccessible` 响应 `WM_GETOBJECT` 前先看 `Weixin.dll` 里一个运行时 active byte——**冷启动为 0 时整棵 mmui 子树不物化**，UIA 只见空壳。实测同进程对照：894×647 与 2574×1414 两种尺寸下树节点数**完全相同**（2 个节点、0 个 EditControl）。vendor `accessibility.py` 会扫出该 byte 的 RVA 热写成 1 并回读校验（树里出现 `mmui::` 才算成功），首次扫 198 MB 的 `Weixin.dll` 约 8 秒，之后按「版本+大小+mtime」缓存。实测预热后 `current_chat()` 与 `search_box_rect()` 均正常返回。修复：删除 `foreground.ensure_maximized`（它每次都会抢走用户窗口），改为 `UiaSender.start()` 里 `_warm_up_uia()` 预热——**必须在启动时做**，否则第一条消息会撞上"字节刚写、树未物化"而被目标会话校验拒绝发送 |
| 2026-10-31 | **修复配置的两个静默坑**：① **通道进程从未加载 `.env`**——平台侧 pydantic-settings 自动读，通道是独立进程只读 `os.environ`，于是"在 `.env` 里填了白名单、通道却没按白名单过滤"且**不报错**。`main()` 现在显式 `load_dotenv(override=False)` 并打印实际使用的文件路径。② **空占位会被当成有效值**：`.env` 里 `NEXUS_CHANNEL_REDIS_URL=` 这种空行，`source.get()` 返回 `""` 而不是缺省值，url 变成空串、出站消费静默连不上。新增 `get_or()`，空字符串视同未设置。同时把白名单语义写进示例：填的是**会话 chat_id**（私聊才是对方 wxid，群聊是 `xxx@chatroom`），填错不报错、只是什么都采集不到 |
| 2026-10-31 | **补齐拟人延迟（P3-R6），消除机器指纹**。用户实测发现大段回复来得太快。查证：191 字的回复从"收到消息"到"发出"全程 **4 秒**（2s 决策 + 1.8s 生成 + 剪贴板瞬间粘贴 191 字 + 0.35s 发送），而真人打 191 字要 2~5 分钟，且**每次延迟都不同**——"稳定"比"快"更致命。`rhythm` 的 calm 档管不到这里：它只控写动作间隔，而这条路径只有两个写动作，中间 `time.sleep(0.35)` 是 vendor 硬编码。补两层：**思考延迟**（收到→生成，随机 4~18s）+ **打字延迟**（发送前，`len/cps` 并 ±25% 抖动，默认 4 字/秒、上限 90s）。无法改成逐字输入（输入法状态不可控、候选词会出错、失败率陡增），只能靠粘贴前等待让整体时长接近真人。**这是故意变慢**，已写入 copilot-instructions 高危操作清单：用户抱怨"回得慢"时不能顺手调快 |
| 2026-10-31 | **闭合 P4-R11 + P4-R10 + P4-R12：私聊能正常对话了**。用户实测发现私聊里说「晚上好啊」Agent 装死：`DEFAULT_RULES` 写死"你在群聊里答疑，只回答与工作、技术相关的具体问题"，模型据此判定"纯寒暄不值得回复"。人设必须分场景——私聊的社交语境不同，寒暄是期待被回应的开场白。新增 `GROUP_RULES` / `DIRECT_RULES` + `rules_for(kind)`。同时补上 `recent_messages`：此前恒为 `""`，模型看不到上一句，带指代的问题（"那要是清完还满呢"）只能靠猜。新增 `ConversationHistoryQuery`，只读、按 `(occurred_at, channel_sequence, message_id)` 元组取当前消息之前的历史，`render_history` 标 `我:` / `对方:` 让模型分得清谁说的。**踩了两个坑**：① 微信 `create_time` 只到秒，用 `occurred_at < before` 时同一秒内的上一条被一起排掉、历史永远为空；② 改成 `<=` + 排除当前 id 后，还没轮到处理的下一条反而进了历史（模型看到"未来的问题"，表现就是答非所问）。正解是完整三元组严格比较，且 `find_pending` 与历史查询必须用同一套排序键。`max_chars` 也从硬编码 200 变成配置项，默认 400（实测 191/198 字两次撞线被截断） |
| 2026-10-31 | **闭合 P3-R7：发送后还原用户窗口**。vendor 的 `ensure_visible()` 为保证截图/OCR 拿到微信画面，会最小化挡住它的窗口，且**从不自动还原**（它的注释明确说批量发送时中途还原会重新挡住微信）。那是为批量发送做的取舍，而我们是"一条消息一次发送"——不还原的话用户每收到一条自动回复，VS Code/浏览器就被吞进任务栏。新增 `NEXUS_CHANNEL_RESTORE_FOREGROUND`（默认 true），在 `finally` 里调 `release_foreground(with_blockers=True)`，失败只记日志不影响"消息已发出"的判定。4 条测试（成功/抛异常/关闭开关/还原失败不改结果） |
| 2026-10-31 | **真机复验 P4-R10/R11/R12 时抓到三个新 bug**（都是"代码看着对、跑起来不对"）：① **`max_chars` 是死参数**——它只进了响应里的 `render.max_chars`，生成器仍用自己 config 的 200 截断，于是出现"响应声明 400、正文被砍到 200"的自相矛盾；`ReplyPipelineCommand`/`GenerateReplyCommand` 都没有这个字段，一路断在中间。② **字数上限与 token 上限脱节**——放宽到 400 字但 `max_output_tokens` 仍是 400，模型写到一半被硬砍、JSON 半截、解析失败，同一条消息每秒重试一次连烧 4 次调用。新增 `output_token_budget()` 让两者联动（1 汉字 ≈ 1.6 token + 96 余量）。③ **不可重试的失败在无限重试**——`DomainError` 根本没有 `retryable` 属性（`LlmUnavailableError` 那个只是写进了 `context` 字典没人读）。把 `retryable` 提为一等属性（默认 False，透传 `LlmCallError.retryable`），worker 对不可重试的失败调新增的 `ProduceResponseHandler.abandon()` 写一条 `no_reply / generation_failed:<code>` 切断重试风暴；可重试的仍保持 pending。顺带处理 `finish_reason=length` 时的残句（实测真实回复以 `\n5.` 结尾，发出去就是"消息没写完"），只在被砍的情况下剪掉纯序号残行 |
| 2026-10-31 | **闭合 P4-R8 + P4-R13**。① **成本从恒为 `null` 到可查询**：`audit.model_calls[].cost_micro_usd` 此前根本没有这个键，跑了十几次真实调用账面上是零。现在按 `ModelPricing`（微美元/百万 token，整数计算，高峰时段自动 ×2）算出来；`chat_actions.cost_micro_usd` 记一次决策的**汇总值**，可直接 `SELECT sum()`。顺手修掉一个系统性偏低：`sendable=False` 分支原先写死空 audit，于是"模型自己拒说"的决策在账面上是零成本，而那些调用都真的花了钱（实测修前 0、修后 53 微美元）。② **审计码结构化**：`reason_code` 曾写成 `model_suppressed:纯寒暄，无工作技术内容，不值得回复`——自由文本混进机器码，既不能 `GROUP BY` 也不能约束长度。现在审计码只留闭集机器码（`model_suppressed` / `output_policy_blocked:<闭集原因>`），模型原话进新列 `chat_actions.model_reason`。迁移 **0004** 顺带补了两个 2026-10-30 遗漏的索引（`ix_chat_actions_target` / `ix_messages_occurred_at` 当时只改了模型和运行中的库，新环境从迁移建库会缺），`downgrade`→`upgrade` 往返已验证。实测：4 次决策 / 3 次回复 / 合计 718 微美元（$0.000718），`GROUP BY reason_code` 正常。另把 `pricing.py` 从 `shared/infra` 移到 `shared/application`——它是纯计算 + 常量价目表，放在 infra 会迫使"用例层依赖 infra" |
| 2026-10-31 | **闭合 TD-7**：`OutboxRelay` 之前是「先用一个 session 裸 `SELECT` 领一批 → 关掉 → 逐条投递 → 每条再开 session 标记」，三步之间没有任何锁。两个实例同时跑就会读到同一批未投递行，同一条事件进 stream 两次。现在整批在**一个事务**里完成「`SELECT ... FOR UPDATE SKIP LOCKED` 领取 → 投递 → 标记」，锁持有到 commit，别人捡不到正在发的行；`SKIP LOCKED` 让并发实例直接跳过被锁的行去取后面的，不排队。`_mark_failed` 改为在调用方事务内退避（原先另开 session 会撞上自己持有的行锁，直接死锁）。新增并发测试：10 条事件、两个 relay 同时 `run_once`，断言合计恰好投递 10 条且无重复。代价是 Redis 慢时行锁持有更久，但只锁 `outbox` 已有行，业务侧插入不受影响 |
| 2026-10-31 | **闭合 P5-R0 / P5-R1 / P5-R4：记忆治理能用了**。① **谓词受控**（14 个，标量 8 / 集合 6）：自由扩展会让一年后出现几万个拼写不同的 predicate，检索与聚合全废；词表刻意偏离「职场档案」，面向水群场景（`interest` / `fandom` / `favorite_food` / `pet` / `personality_tag` / `mbti` / `zodiac` / `plan` / `dislike` / `city` / `hometown` / `nickname` / `occupation` / `age_group`）。② **集合谓词只能更新成并集**：`uq_fact_records_active` 规定同一 `(subject, predicate)` 至多一条 ACTIVE，"他又多了一个爱好"插第二行会被数据库拒绝。③ **身份用 uuid5 从 `(tenant, instance, channel_user)` 确定性派生**，并发下同一条消息被多个 worker 看到也只产生一个身份，不需要"先查再插"。④ **抽取在回复落库后同步执行**，用 `is_low_information` 预筛闲聊（实测闲聊 0 次模型调用）。⑤ **画像注入回复 Prompt**：`describe` 渲染成「称呼/城市/爱好…」，回复里真的能答出对方名字。⑥ **隐私：值敏感才拒绝整条，原文只打码**——一句话里顺带提了手机号不该连带丢掉"我喜欢摄影"，但手机号绝不能进 `text_snippet` |
| 2026-10-31 | **记忆落库踩到两个只有真实数据库才暴露的坑**（内存替身测试全绿、真库一跑就炸）：① **候选行先于事实行写库** → `memory_candidates.resulting_fact_id` 外键指向还不存在的 `fact_records` 行，直接 `ForeignKeyViolation`。改成先收集候选、写完成事实、再写候选。与「新会话先 `save()` conversation 再 `add()` message」同源。② **同秒改口**：微信 `create_time` 只到秒，旧事实与本次观察的 `valid_from` 可能完全相同，而领域层要求有效期非零长（`valid_to > valid_from`），supersede 直接抛错、更新丢失。改成把生效时间推到旧事实 +1 秒（已在源数据噪声底噪之上）。另外发现**同一消息里两条集合候选会产出「被取代的旧并集 + 新并集」两行**，改为先按谓词收敛：标量取置信度最高的一条，集合先并成一条。三项都补了集成测试（`test_memory_persistence.py`，6 条，含"故意违反部分唯一索引"的约束测试） |
| 2026-10-31 | **闭合 P5-R2 / P5-R3：更早说过的话能召回来了**。① **补齐两个 Port**：`IEmbeddingProvider`（`shared/application/embedding.py`）与 `IRerankerProvider`（`rerank.py`），适配器在 `shared/infra/embedding_siliconflow.py`，只依赖 httpx。`model_id` + `model_revision` 挂在 provider 上而不是让调用方从配置另取一份——那两份可以悄悄不一致，而这种不一致只在"检索结果莫名变差"时才被发现。② **检索管线固定三步且顺序不可换**：硬过滤（租户/会话/模型版本）→ 向量近邻 → rerank 重排。reranker 只改善排序、不做过滤，这是选型文档 §12 划的边界。③ **索引写在会话模块而不是 knowledge**：`embeddings.object_type` 显式列了 `message`，"谁拥有对象谁写它的向量"，去 knowledge 里读 `messages` 表会变成跨模块数据耦合。④ **成本控制**：`index()` 先查已存在再决定嵌入哪些，同一条消息被通道重投时不再付费。⑤ **失败方向**：嵌入/rerank 挂了都返回空，和记忆一样是增强项——它坏了最多答得笨，不该让消息卡在 pending 反复重试。⑥ **402 额度不足判为不可重试**，并把"Key 有效、需充值"写进错误信息（原始报错 `Sorry, your account balance is insufficient` 会让人以为 Key 配错了）。实测：6 条历史消息、3 个语义查询 Top-1 全对、重复索引返回 0、端到端回复里出现了只可能来自召回第 2 条的内容 |
| 2026-10-31 | **召回渲染的排序错误（实测抓到）**：`render_recalled` 最初按 `occurred_at` 升序，等于把 reranker 的第一名排到最后，检索做的功全扔。问"你家宠物最近还闹腾吗"时，最相关的"我家猫又把花盆打翻了"被排到第二位。改成「**相关性降序 + 每行带时间戳**」：时间靠时间戳传达，不靠行的先后——只给相关性不给时间会让模型把一周前的状态当成现在的，两个信息都得有 |
| 2026-10-31 | **闭合 P5-R5：遗忘真的能删干净了**。新增 `ForgetExecutor` + `POST /internal/forget`。① **三处物理删除**：`fact_records`（含 SUPERSEDED 历史，按主体+谓词不按状态筛）、`memory_candidates`、`embeddings`。② **向量按「被遗忘的值」再清一遍**——这是最容易漏的一步：事实删了但当初那句话的向量还在，语义召回照样把它捞回来。方向刻意选"宁可多删"。③ **未实现的子系统报 `not_applicable` 而不是成功**（`graph_projection`/`summary`/`cache` 目前不存在）：算成成功会让审计说谎，将来真接入时会以为历史请求已清过。同理 `completed_targets` 只记真正做完的。④ **先登记 pending、逐目标落进度、最后关单**：多存储之间没有分布式事务，崩溃时留在 pending 才是诚实信号；删除幂等，重跑安全。⑤ **审计留痕但不留内容**：`detail` 只放计数与目标名，放内容等于没删 |
| 2026-10-31 | **遗忘实测抓到两个只有真库能暴露的 bug**：① **目标按名字排序执行，`fact_history` 排在 `structured_fact` 前**——原先靠"`facts.count == 0` 就再删一次"判断是否已删过，导致第二次 DELETE 返回 0 条并覆盖第一次的结果，向量按值清理静默丢掉。改用显式 `facts_done` 标志。② **`messages` 表没有 `tenant_id` 列**（租户在 `conversations` 上），清理消息向量的 SQL 直接用 `m.tenant_id` 真库直接报错；必须 join 会话表收窄，少了这步甚至是跨租户删除 |
| 2026-10-31 | **顺手做掉 embedding 双算**：一条新消息会被嵌两次（一次当召回查询、一次当待索引内容），同一个 `(模型, 文本)` 的向量是确定性的。新增 `CachingEmbeddingProvider`（固定容量 LRU，默认 512 条 ≈ 4MB），实测 `hits=1`。两个细节：缓存键必须含模型身份（换模型后向量完全不同，混用会让相似度失去意义）；部分命中时结果要回到原位置（顺序错位的症状只是"检索不太准"，最难查） |
| 2026-10-31 | **会话内触发遗忘（先问后删）**。说「忘掉我住在哪个城市」不再需要调接口。① **不自动执行**：删除不可逆，而意图识别有误判空间（「我忘了成都的地址」不是遗忘请求），所以固定「识别 → 登记 `awaiting_confirmation` → 问 → 确认才删」。② **确认语与确认判定都不经模型**：让模型生成"要删吗"的问句，它可能在问句里自行判断删哪些、甚至在没人确认时就说"已经删好了"；而「确认/取消」是闭集短词，规则判定准确且零成本。只认**整句就是短词**——「确认一下明天开会时间」不算同意。③ **确认态落库**：放进程内存的话，重启后用户回「确认」会被当成普通消息。④ **有效期 15 分钟**：过期后回「确认」不执行。⑤ **系统回复仍写 `chat_actions`**：`forced_reply` 走 pipeline 的强制分支，不写就会让这条消息被反复重扫、反复问一遍 |
| 2026-10-31 | **会话内遗忘实测抓到三个 bug**：① **`requested_at` 用数据库 `now()`、TTL 判定用消息 `occurred_at`，两个时钟不同源**——实测「确认」永远被判过期，数据根本没删。改成登记时用消息时钟，两次时间必须同源。② **身份 `ensure` 冲突时返回派生 ID**：`(tenant, instance, channel_user)` 唯一约束冲突时 `DO UPDATE` 不改主键，若派生值与既有行不同，调用方拿着"库里不存在"的 ID 去写 `fact_records` 直接外键失败。改成 `RETURNING identity_id` 返回库里那行的 ID——**宁可让老行赢，也不分叉出第二个身份**（分叉后同一个人会有两份画像）。③ **意图预筛的断言过强**：「我忘了带钥匙」含「忘」和「我」，规则无法与遗忘请求区分，必须问一次模型。原先测试断言"不该调用模型"是错的，改成断言"调用了但没产生请求" |
| 2026-10-31 | **闭合 P5-R6 / P4-R3 / P4-R5：证据门禁真的生效了**。此前 `OutputPolicy` 只看 `Claim.verification`，而自动回复路径从来没填过 `claims`——门禁在真实对话里形同虚设。现在回复生成后抽陈述 → 绑证据 → 重跑门禁 → 验不过的句子删掉、其余照发。① **抽取范围是实测改出来的**：第一版把"具体数字、版本号、命令、错误码"也算成需证据陈述，实测让它写一条删除日志的命令时抽出 8 条陈述全无据可依、整条回复被拦；这类技术判断在本产品里没有可查语料，永远无法满足。现在只守"模型替你回忆一件没发生过的事"这一类——它有明确依据来源（画像 + 会话历史），能核验、也真的会出错。② **证据池由服务端构造**，只放本轮真的喂给过模型的材料；引用在池里本身就是一层核验，`msg` 引用仍查库核对会话归属。③ **失败方向往"少拦"倒**：抽取失败/输出坏/模型编造正文里不存在的陈述 → 零 claims，退回没有门禁的行为；一条验不过 → 删句其余照发，只有全删光才不发 |
| 2026-10-31 | **陈述核验顺带修掉三个静默缺陷**：① 核验是真实模型调用，用量必须并进 `draft.usage`，否则 `cost_micro_usd` 少算一整趟——正是 P4-R8 要防的错账。② 审计码区分：被门禁拦下记 `output_policy_blocked:unsupported_claims`，不再冒充 `model_suppressed`（两者排查方向完全相反）。③ **空输出判为可重试的 `LlmUnavailableError`** 而不是不可重试的 `invalid_value`——实测同一个问题偶发拿到 `content=''`，判成不可重试就被 `abandon` 掉，用户看到"它不回我"而原因跟问题无关 |
| 2026-10-31 | **闭合 P6-R3 / P6-R6：可观测有了**。① `GET /internal/stats` 给出窗口成本、按 `reason_code` 分布、按天趋势、本月累计与预算状态、记忆四计数（活跃事实 / 候选 / 已完成遗忘 / 已索引向量）。② `GET /internal/trace/{message_id}` 按消息 ID 还原「事件 → 消息 → 决策 → 投递」，**缺哪一环返回 null 而不是合成完整记录**——trace 的价值全在"能看出哪一步没发生"。③ **不加 `trace_id` 列**：`message_id` 在会话内唯一，join 起来就能还原端到端，比额外维护一列更不容易出现"某一步忘了写"。④ **月度预算闸**：超预算后 worker 停止生成（`budget_exhausted`），检查有 5 分钟间隔——每条消息都跑一次月度 SUM 等于给每次回复加一次聚合查询。预算没有后果就只是装饰 |
| 2026-10-31 | **给硅基流动 API Key 一个落地位置**：`Settings` 里原先只有 `deepseek_api_key`，P5-R2 因此卡住。按 DR-002「按能力分配供应商」新增 `NEXUS_SILICONFLOW_API_KEY` / `BASE_URL`（Embedding / Rerank / ASR / TTS 走这家，对话仍走 DeepSeek）。缺 Key 时整块降级不阻断启动 |
| 2026-10-31 | **真机连测抓到"只回一次"的两个根因**（`d896ac7`）。① **全屏保护静默删回复**：`skipped → break → sent_parts==0 → ACK`，把一条已生成、已花过钱的回复确认掉，日志只有一行 INFO，与"模型没生成"无法区分。改为三档语义——已发送过/熔断中/速率超限才是**故意**丢弃，全屏跳过**不 ACK**、15s 起退避重试、最多 5 分钟，超时 WARNING；多段部分跳过时靠 `part_key` 幂等只补缺段。② **配额把私聊限成"一小时三句"**：`passive_hourly=3` 把 `SendKind`（谁发起）与新增的 `SendScope`（私聊/群聊）两个正交维度压成一条线。`decide()` 的 `scope` 强制无默认值，私聊放到 300 条/时、1000 条/天，群聊 10/时、30/天；通道 `rate_guard` 同步分档（`@chatroom` 后缀判定），两层不同口径等于没改 |
| 2026-10-31 | **时延按七段时间账调参（用户明确同意）**：worker tick 3.0→0.5、通道轮询 2.0→1.0（纯工程延迟，共省约 1.8s）；`THINK_DELAY` 4~18→2~8、`rhythm` `calm`→`natural`（风控参数，省约 10s）。预期 31s→18~19s。`TYPING_SPEED_CPS` 与 `verify_target_chat` 未动。同时把「不要缩短 THINK_DELAY」这条旧规矩改写成「先算时延账 → 只动工程延迟 → 风控参数需明确同意并写回基线表」——旧写法与实际批准的基线互相矛盾 |
| 2026-10-31 | **「自己的思想」方案成文**（[心智模型 M1–M6](全渠道智能会话Agent平台_心智模型设计方案_M1-M6.md)）。调研四个成熟来源：Generative Agents（记忆流+反思+规划，[arXiv 2304.03442](https://arxiv.org/abs/2304.03442)）、MemGPT/Letta（分层记忆+自我编辑+heartbeat 内心循环，[arXiv 2310.08560](https://arxiv.org/pdf/2310.08560)）、Character Card V2（角色一致性、示例对话胜过形容词）、Replika/Character.AI（关系等级+情绪衰减+model decay 作为安全设计）。核心结论：**知识图谱不在这条线上**——它解决"懂得多"，不解决"像人"；而我们已有 60% 底座（`AutonomyBudget` 的 energy 带 replenish、`ConversationState.pending_questions` 就是未了的事、`reduce()` 就是状态演化范式），缺的只有心情/关系/反思/独白四块。六个关键决策：状态进动态段不动稳定前缀（保缓存）、状态演化必须是纯函数（可重放）、内心独白与回复同一次调用产出（零额外成本）、「我的看法」与「关于用户的事实」物理隔离（防撞证据门禁）、状态只影响怎么说不管发不发（风控归代码）、状态必须衰减（不衰减必然失真） |
| 2026-10-31 | **证据门禁把人设的核心互动删了（真机对比暴露）**。私聊里被叫「肥鱼」会纠正，群聊里直接默认。查下去不是语气问题，是**抽取器把「是鲸鱼宝宝啦」判成"关于对方/本次对话的无据陈述"删掉**——自我称呼是角色设定，本来就没有证据可查，必然判无据；而抽取是模型调用，抽中与否还抽风（三次里两次抽到、一次没抽到），于是"同一套人设、两个场景行为不一致"，极端情况下整条回复被删空 → `no_reply`。修法：`_SYSTEM_PROMPT` 明确排除「助手关于自己的说法」（含具体误判例子）。同时把群聊规则里"**可以**轻轻纠正一句"改成"**必须**纠正一句"——旧写法是可能性不是约束，按 W3 的老教训模型不会执行。回归测试守两处：prompt 里的排除句、GROUP_RULES 里的「必须」 |
| 2026-10-31 | **人设从代码里搬出来（`config/personas/ds_whale.md`）**。此前 `AutoReplyConfig.persona` 取内置 `DEFAULT_PERSONA`（"直接、简短、不说客套话"），`Settings` 里**没有任何 persona 配置项**——换人设只能改 Python、重跑 mypy。新增 `NEXUS_AGENT_PERSONA_FILE`（文件缺失回退并打 **ERROR**，绝不静默回退）、`NEXUS_AGENT_DISPLAY_NAME`（通道启动自检比对真实微信昵称，不一致只 WARN）。人设三层分离：身份/语气进 persona，契约留在 `*_RULES`（`rules → persona` 的顺序让契约天然优先）。**`_IDENTITY_RULE` 删掉"普通人"**——它排在 persona 前面，会压掉「鲸鱼宝宝」。群聊加社交距离约束（话更短、不主动撒娇），但保留「肥鱼→鲸鱼宝宝」这个纠正互动。真 LLM 四探针零禁用词命中：具体偏好 / 不出戏 / 关心落到具体事 / 被叫肥鱼会纠正 |
| 2026-10-31 | **W5 真机复测抓到两个问题并修正**。① **半合并**：静默窗 1.5 秒远小于实测打字间隔（3~6 秒），而且只在"已看到第二句"时才等，导致对方连发三句只合并了前两条。改为**无条件去抖**，窗 1.5→6.0、上限 10→20、轮数 3→4；单条消息平均多等约 1 秒，明确接受。"半合并比不合并更难理解"记入 W5 风险表。② **人设自相矛盾**：私聊/群聊规则里**从来没写过"你是个什么样的人"**，模型用"我是语言模型"填空，于是同一轮里出现「我不吃东西，没法陪你涮」+「番茄锅我完全能吃」，并且 90 秒内把「几点？」问了两遍。新增 `_IDENTITY_RULE`（会吃饭、有自己的口味、别说自己是程序）与 `_CONSISTENCY_RULE`（不自相矛盾、不重复问）。真 LLM 复测：3 条连发 → 1 次调用 / 1 条回复 `火锅，辣的。清汤那种没什么意思。` / 3 行审计 |
| 2026-10-31 | **W5 消息聚合落地（读完整再回）**：worker 从"一次一条消息"改成"一次一个轮次"。`PendingTurn` + `select_turn()` 挑批（同会话、群内遇非 directed 即止、超上限取最后 N 条），`render_turn()` 渲染整批，`chat_actions` 批尾写 `reply`、其余写 `merged:merged_into:<批尾>`、超额写 `merged_overflow`。静默窗 1.5s **吸收进已有 `think_delay`**，单条消息零额外延迟；硬上限 10s 防话痨永不回复；媒体立即 flush；遗忘确认逐条判定不参与合并。真链路（真实 DB + DeepSeek）验证：连发 3 条 → 1 次调用、1 条回复、3 行审计、配额只算 1。实现中被真实链路纠正两处：快照条数必须是 `2×上限`（否则溢出消息看不见）、`HistoryCursor` 必须用**批首**（否则同批消息在 Prompt 里出现两遍）。测试 573→582 unit+contract、集成 +3 |
| 2026-10-31 | **W5 调研成文**：对照 OpenClaw（debounce 2000ms / whatsapp 5000 / telegram 300ms、媒体立即 flush、控制指令绕过）、Chatwoot Captain（延迟 job + 执行时跳过过期任务）、n8n debounce 节点（Max Wait Time / Max Messages / Redis Lua 原子）、AstrBot combine-messages（指令不合并）、语音 agent endpointing（静默阈值 + max wait + 语义端点检测），提炼出六条被独立验证的规则，写成《微信聊天功能开发清单_W5》 |
| 2026-11-02 | **W6 心智模型 M1–M6 落地：让她「一直是她」**。新增 4 张表（`agent_moods` / `relationship_states` / `agent_thoughts` / `agent_reflections`，迁移 0005，与 `fact_records` **物理隔离**）、`domain/mind.py`（`Mood`/`Relationship`/`TimeBand`/`settle`/`feel`/`ReflectionGate`，全部纯函数可重放）、`application/mind.py`（`MindService` / `MindSnapshot.render` / `ReflectionWriter` / `ReflectionRunner`）。状态走**动态段**（`## 此刻的你` 排在记忆与历史之前），稳定前缀一个字不加，缓存不受影响。心情与关系由模型在同一次调用里顺带自评的 `feeling`（闭集六值）驱动——关键词猜情绪误判率太高，而多一个字段是零额外调用零额外延迟；代码仍掌握全部边界（闭集、增量表、衰减、只影响怎么说不影响发不发）。`thought` 与回复同一次产出、落 `agent_thoughts`、**永不进 outbox**。真模型探针（`scripts/probe_mind.py`）抓到两处「看起来对、跑起来空转」：① 增量 0.08~0.18 太小，四轮挑衅后注入文本**逐字相同**，等于注入空气 —— 提到 0.12~0.30 并把 `explain()` 从三档拆到 valence 五档 × patience 四档；② 耐心 4h 半衰期会让**一个人**的气污染她对**所有人**的态度（迁怒），改为 90 分钟。修完：生人 `在啊` vs 熟人 `在。/ 你倒是冒头了，这几天没声没息的`；挑衅四轮 `neutral→annoyed→annoyed→warmed` 且注入文本逐轮变化。M2（记忆流重要性）**本期未做** —— 先证明有收益再动贵的链路。662→664 unit+contract、119→126 集成 |
| 2026-11-02 | **M7–M11 心智模型第二阶段落地：从「有状态」到「有社交」**。真机连测（16 次决策、13 条独白）暴露三件事：① 心情被线性累加打到 `(-1.0, 1.0, 0.0)`，每轮注入「已经很不耐烦了」，用户原话是「回答很生硬，氛围很冷」；② 群聊里她答完一句，对方追问「你生气了吗」因为没 @ 就完全不理；③ 拍一拍 sender 是 `unknown`、正文是「有人拍了拍你」，被当低信息量系统消息整条丢掉。改法：**心情从「增量累加」改成「朝目标点做指数移动平均 + 习惯化」**（依据 ALMA 分层情感模型的饱和与习惯化机制），`annoyed` 的渐近线是 −0.45，`-1.0` 从结构上不可达；新增**表达策略层** `CopingStyle`（阴阳 / 卖萌装委屈 / 短怼 / 冷落），注入的是「烦了该怎么表现」而不是「你有多烦」，并明确禁止用冷场表达情绪；`attitude`（12h，跟着 wxid 走）与 `warmth`（7d）分轴，表达强度 `severity = 0.7×对他的态度 + 0.3×我的心情`，**心情差不会迁怒朋友**；对话粘性用邻接对规则（同一人 / 10 分钟 / 3 连轮 / 别人被 @ 时不接），`derive_turn_context` 从已装配历史算、不额外查库；拍一拍走模板池零模型调用，额度落 `nudge_log`（5 分钟/人、30 次/天、≥3 次转玩笑拒收，且**模板去钱化**——原稿的收费玩笑有交易隐喻风险）；反思输入改成**按人跨所有会话聚合**（事实本来就跨会话，缺的一直是反思）；证据门禁加**四类禁入清单**（自我状态 / 玩笑反讽 / 自我称呼 / 对对方情绪的推测）。实现中被真跑纠正三处：档位粒度又落在不可达区间（怼一次和两次注入同一句话）、`ATTITUDE_ALPHA=0.5` 让一句道歉把态度从 −0.39 翻到 +0.10、拍一拍不能往 `SystemPart` 加字段（`additionalProperties:false`）。真模型探针四轮：coping 前三轮 warm、第四轮 tease_back，**无一轮变冷、无误入 stonewall**；第三轮独白「刚才冲我那股劲儿原来是外面受的气，行吧，那也不能白冲我」。664→695 unit+contract、126→128 集成、通道 128→133 |
| 2026-11-03 | **P1–P5「她自己的偏好」与主动发起落地：她终于有「我是谁」**。查证发现现有的兴趣分**语义本身是错的**——`interest_terms(channel_user_id=发送者)` 算的是「这条消息和**发言人**在乎的东西有多像」，可群里 A 聊他自己喜欢的摄影，她凭什么插话？真人是「这事**我也**在乎」才接话。于是①偏好分家：用户画像回答"他是谁"（`fact_records`，进证据池），她的偏好回答"我是谁"（`config/preferences/ds_whale.json` 种子 + `agent_preferences` 长出来的，迁移 0007，**永不进证据池**）；②兴趣分换主体，喜欢项走 embedding 逐条取 max，厌恶项改走**字面模式**；③G1–G5 五道闸门防回音室（新偏好只能来自「别人推荐 + 她当时 pleased/warmed」，她自己的话不算——这是命门）；④`domain/hanging.py` 检测悬着的话头，私聊可主动补一句。**真机实测推翻了方案里的两处结论**：阈值 0.58 是假的（那轮"最高分"其实是厌恶项的分，喜欢项从未胜出），真实分布是相关 0.698~0.791 / 不相关 0.481~0.581，正确阈值 **0.64**；厌恶项不能用 embedding——`你在干嘛呢` 被判成 0.696 的「被问是不是 AI」、`这道题好难啊` 被判成 0.673 的「被当工具」，这不是阈值能修的，是"第二人称句子和关于她的话在向量空间里本来就挨得近"。还抓到一个只有真 probe 才看得见的 bug：`tuple(str(list))` 把 `topics` 拆成了单个字符，**单测和 mypy 全绿**，只有真 embedding 的分数乱飘才暴露。真模型探针：连问五次「你喜欢吃什么」，4/4 落到具体口味（火锅牛油 + 芝士蛋糕），第四次回「这都第五遍问啦，你是不是根本没在听我说话」——有脾气，不是 FAQ。P5 默认关闭（`NEXUS_FOLLOW_UP_ENABLED=false`），群聊主动开口仍不做。785→824 unit+contract、128→137 集成、mypy 112→174 文件 |
| 2026-10-31 | **发现并修掉主动配额的计算漏洞**：发送账本原先只把 `reason_code='interest_match'` 记成主动，于是 P5 的 `follow_up` 被记成被动，`proactive_daily=1` 永远数不到它——症状是"她一天之内反复主动找你"，而配额日志显示一切正常。改成理由码集合 `{interest_match, follow_up}`，并明确 `continuation` **不算**主动（那是对方挑起的对话，且自己有 3 连轮硬上限）。补两条集成测试钉住。**以后每加一条"没人点她也开口"的路径，都必须加进这个集合** |
| 2026-10-31 | **群聊兴趣接话落地：四条限制 + 影子模式**。用户拍板「先影子观察，明天审记录再决定真发」。四条限制：**B** @ 了别人的消息不接（插进别人正在进行的对话比接错话题更招人烦）；**C** 群里必须「还热着」（30 分钟内 ≥2 条别人的消息，含当前这条——死群里突然接旧话题是最强的机器指纹）；**D** 主动插话字数收紧到 **40**（被动是 200，字数连带打字时长）；**E** 全局每天主动 ≤ **15** 次（单群 1 次/天只能保证她在一个群不吵，群一多就线性放大）。影子模式落到 `produce_response`：不写 outbox、**不推进 `last_agent_action`**（否则「其实没说话」却触发冷却，把真回复拦掉）、记 `kind='no_reply'` + `reason_code='interest_shadow'`、打算说的话进 `model_reason`（`would_say:` 前缀）。**默认 `interest_shadow=True` 是刻意的失败方向**——忘了配这一项时得到的是「判断了但没说」，不是「按未验证的标准开口了」。真机验证：`no_reply / interest_shadow / would_say: 牛油锅还问什么，去啊，我这就饿了`，outbox 0 条、决策标记 1 条、主动额度 0。837 unit+contract / 144 integration |
| 2026-10-31 | **决定：群聊兴趣接话先开影子模式**（用户拍板）。她照常算分、照常写 `chat_actions`（`reason_code='interest_shadow'`）但**不发送**，3 天后（**2026-11-01**）看命中原文再决定是否真发。已写入 §9 第 25 条，含审查 SQL 与合格线。同时确定四条限制：`@别人` 的消息不接、群里必须"还热着"（30 分钟内 ≥2 条别人的消息）、主动插话字数单独收紧到 **40 字**、全局每天主动总次数上限 **5 次**。新增启动脚本 `start-nexus.bat` / `stop-nexus.bat`（6 项启动前体检；停止只杀 8000 端口进程与命令行含 `nexus_channel_wechat` 的进程，不按名字杀 python） |

---

## 9. 下次继续的入口

> 这一节是给「下次打开这个仓库的人」（包括未来的自己）看的。
> 先读完再动手，能省掉至少半小时的重复排查。

### 9.1 当前状态（2026-11-01 收工）

代码全部已提交并推送（`main` → `origin/main`），**无未提交改动**。最新提交 `34ec8d8`。
Redis / Postgres 容器仍在运行；平台与通道是否在跑见本节末尾。

> **下一批工作已单独成文**：
> [全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md](全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md)
> 承载 W1–W4 的任务编号、设计约束、风控红线与验收门槛。本文件只记进度。

**群聊测试的前置修复已完成**（两个提交）：

- `fix(P5-R2,P4-R10)` — 群聊召回按发言人收窄、历史按「成员1/成员2」编号，
  A 说过的话不会串给 B。
- `fix(P3-R7)` — 群消息剥掉 `wxid_xxx:\n` 发送者前缀；`@` 改为按**昵称**识别
  （微信正文里 `@` 渲染成 `@李孬蛋\u2005`，从不出现 wxid）。

**目标测试群已定位**：`fishTest` → `45019369125@chatroom`（3 人）。

| 群成员 | wxid | 昵称 |
|---|---|---|
| 群主（大号） | `wxid_zmc0nknlz49h22` | `+` |
| 另一个真人 | `wxid_vjxd2y9fhbd422` | `李孬蛋` |
| **小号（Agent 自身）** | `wxid_nnl7suo7iwyd22` | `我真的不是肥鱼` |

同账号另一个群「西安桌游gogo」（`57171225270@chatroom`）是**真实群**，
**不要**加进白名单，也不要在那里做任何实验。

重启（两个终端）：

```powershell
# 1. 平台（含 outbox relay + 自动回复 worker）
uv run uvicorn nexus.bootstrap.api:create_app --factory --host 127.0.0.1 --port 8000 --log-level info

# 2. 微信通道（含入站采集 + 出站消费）
cd channels/wechat_desktop
uv run python -m nexus_channel_wechat
```

**本地 `.env` 关键配置**（在 `.gitignore` 里，未提交）：

| 配置 | 值 | 含义 |
|---|---|---|
| `NEXUS_CHANNEL_SEND_BACKEND` | `dry` | **只看不回**。改 `uia` 才真发 |
| `NEXUS_CHANNEL_WHITELIST` | `wxid_zmc0nknlz49h22,45019369125@chatroom` | 大号私聊 + fishTest 群（填的是会话 chat_id） |
| `NEXUS_CHANNEL_SELF_WXID` | `wxid_nnl7suo7iwyd22` | 小号（Agent 自身） |
| `NEXUS_AGENT_CHANNEL_USER_ID` | `wxid_nnl7suo7iwyd22` | 平台侧排除"自己发的消息"，为空则不启动 worker |
| `NEXUS_MONTHLY_BUDGET_MICRO_USD` | `5000000` | 月预算 $5 上限，跑飞了会自动停生成 |
| `NEXUS_AUTO_REPLY_*` | 默认 | 间隔 3s / 回看 300s / 思考延迟 4~18s |

### 9.2 验证真发（✅ 已于 2026-10-31 01:26 完成）

**证据链（不是"看起来像成功"，三条独立证据互相印证）**：

1. 微信本地库 `get_messages("wxid_zmc0nknlz49h22")` 里存在 `local_id=257`，
   `sender='wxid_nnl7suo7iwyd22'`（小号 = Agent 账号），内容是一段模型生成的
   排查步骤——不是人手能顺手打出来的。
2. `outbox` 里对应 `response_id=resp:wxid_zmc0nknlz49h22:8223837f...`。
3. Redis 存在 `nexus:sent:wx-1:resp:wxid_zmc0nknlz49h22:8223837f... = 1`。
   **这个键只在 `send_text` 返回 ok 后才写**，而 ok 的前提是 vendor 的
   `send_msg(verify=True)` 做了数据库回读确认。

两次成功的实测对照：

| 时间 | 输入 | 输出 | 耗时 | 备注 |
|---|---|---|---|---|
| 01:18:47 | Redis内存满了怎么办 | 完整排查步骤 | 12 秒 | **尚未加拟人延迟**——正是这次让用户提出"回得太快" |
| ~01:26:54 | Redis官网在哪里 | `redis.io` | ~15 秒 | 思考 13s + 打字 2s，**新代码生效** |

**结论：`uia` 真发送路径已验证可用，包括拟人延迟。** `ensure_maximized` 删除后
小窗口下同样能发——印证了 §9.4 第 1 条。

**2026-10-31 09:5x 的补充复验（零风险，只起平台不起通道）**：注入三条事件模拟私聊，
回复进 `outbox` 但不发送，直接看生成结果：

| 输入 | 输出 | 结论 |
|---|---|---|
| 晚上好啊 | 「晚上好，什么事？」 | P4-R11 生效，不再当寒暄拒答 |
| Redis 内存满了会怎样 | 361 字完整回答 | `max_chars` 生效（此前被砍到 200） |
| 那要是清完还满呢 | 377 字，开头「清完还满，说明…」 | P4-R10 生效，明确承接上文 |

这次复验同时抓出三个新 bug（`max_chars` 是死参数、字数与 token 上限脱节、不可重试的
失败在无限重试），详见变更记录。

复验方法（改动发送路径后重跑）：

```powershell
# 起服务后，用大号私聊小号发一条 20 字左右的技术问题，等约 30 秒
docker exec nexus-postgres psql -U nexus -d nexus `
  -c "SELECT kind, reason_code, target_message_id FROM chat_actions ORDER BY action_id DESC LIMIT 5;"
```

通道日志期望看到：`模拟打字 X.Xs（N 字）` → `已发送 → <显示名>（M.Ms）`。

失败时按这个顺序排查：

| 症状 | 原因 | 处理 |
|---|---|---|
| `目标会话校验失败` | UIA 树没物化（预热失败）或会话名解析错 | 看启动日志有没有 `UIA 控件树已就绪` |
| `窗口未就绪` | **该分支已删除**，出现说明跑的是旧代码 | 重启通道 |
| `已操作发送但数据库未确认` | `retryable=False`，**不会重试** | 去微信里人工确认是否已发出 |
| 完全没反应 | 消息被判 `no_reply` | 查 `chat_actions.reason_code` |

### 9.2b 记忆治理实测（2026-10-31，零风险：真实 DB + 真实 LLM，不碰微信）

用 `build_container()` 直接调 `ConversationMemory.observe/describe`，不经通道、不发消息：

| 输入 | 结果 |
|---|---|
| 我叫阿澈，在成都做建筑设计，平时喜欢摄影和爬山 | 4 条 ACTIVE：`nickname=阿澈` / `city=成都` / `occupation=建筑设计` / `interest=摄影、爬山` |
| （describe） | 「- 称呼：阿澈 / - 职业/身份：建筑设计 / - 所在城市：成都 / - 爱好：摄影、爬山」 |
| 我上周搬到杭州了，以后叫我澈哥 | 旧的 `city`/`nickname` 变 `superseded` 并关闭有效期，新的两条 ACTIVE |
| 对了我还喜欢骑行 | `interest` 版本链 = `摄影、爬山`(superseded) → `摄影、爬山、骑行`(active) |
| 我电话 13800001111，最近开始学吉他，住…人民路 5 号 3 栋 | 只抽到 `interest`，且 `text_snippet` 里没有手机号与门牌 |
| 今天天气不错啊 | 0 候选（闲聊不产生记忆） |

这次实测抓出两个只有真实数据库才暴露的问题：**候选行先于事实行写库导致外键失败**、
**同秒改口会让 `valid_to == valid_from` 被领域层拒绝**。两者都补了集成测试。

### 9.2c 语义召回实测（2026-10-31，零风险：真实 DB + 真实硅基流动 + 真实 LLM，不碰微信）

六条历史消息入库（摄影 / 镜头 / 爬山 / 猫 / 加班 / 天气），全部索引后：

| 查询 | Top-1 召回 | 是否命对 |
|---|---|---|
| 你那个相机用得怎么样了 | 我最近在学摄影，买了个二手微单 | ✅ |
| 你家宠物最近还闹腾吗 | 我家猫又把花盆打翻了 | ✅ |
| 你们公司消息队列换成什么了 | 公司那套 Kafka 终于换成 Redis Stream 了 | ✅ |

- **重复索引返回 0**：`index()` 先查已存在，不为同一条消息再花一次嵌入调用。
- **排除生效**：排除 Kafka 那条后，Top-3 里它不再出现。
- **端到端**：把那 3 条召回塞进真实 Prompt 生成回复，回答里出现了
  「爬山的话16-35那类超广角」——「爬山」只来自召回的**第 2 条**，
  证明模型确实读到了召回段，而不是复述最近两轮。

**这次实测抓到的一个设计错误**：`render_recalled` 最初按时间排序，结果
reranker 的第一名被排到最后（问"你家宠物"时最相关的"猫打翻花盆"排第二）。
改成「相关性降序 + 每行带时间戳」——时间信息靠时间戳传达，不靠行的先后。

### 9.2d 遗忘实测（2026-10-31，零风险：真实 DB + 真实硅基流动，不碰微信）

三条消息入库（两条提到「成都」、一条无关），事实里有一条 `city=成都`：

| 步骤 | 结果 |
|---|---|
| 遗忘前召回「我现在住在哪个城市」 | Top-1 = 我上个月搬到成都了（score 0.4033） |
| `POST /internal/forget`（predicates=["city"]） | `status=completed`，facts=1，vectors=**2** |
| 遗忘后同一查询 | 只剩「最近在琢磨换工作」，含『成都』的 **0 条** |
| `fact_records` | 空 |
| `forget_requests` | `completed`，`completed_targets` 只含真正做完的四个 |
| `audit_log` | `memory_forgotten / completed`，detail 里**不含**「成都」 |
| 重跑同一请求 | facts=0，`completed`（幂等） |

`vectors=2` 是关键数字：一条是事实本身的向量，另一条是**包含「成都」的消息向量**。
只删前者等于"用户说忘掉，语义检索还能召回"。

**这次实测抓到的两个真 bug**：

1. **目标按字母序执行，`fact_history` 排在 `structured_fact` 前面**。原先用
   "`facts.count == 0` 就再删一次"判断是否已删过，于是第二次 DELETE 返回 0 条并
   **覆盖**掉第一次的结果——向量按值清理静默丢掉了。改用显式的 `facts_done` 标志。
2. **`messages` 表没有 `tenant_id` 列**（租户在 `conversations` 上）。清理消息向量
   的 SQL 直接用 `m.tenant_id`，真库直接报 `column does not exist`。必须经会话表收窄
   ——少了这一步甚至会是跨租户删除。

### 9.2e 会话内遗忘实测（2026-10-31，零风险：真实 LLM + 真实 DB + 真实硅基流动，不碰微信）

走完整 `AutoReplyWorker` 路径，只是不发消息（用 StubProduce 记录命令）：

| 用户说 | 系统回 | reason_code | 经模型 |
|---|---|---|---|
| 忘掉我住在哪个城市这件事 | 我要删掉关于「所在城市」的记忆…回复"确认"执行；回复其它任何内容都视为取消。 | `confirmation_requested` | 否 |
| 等等，我先问个别的 | （正常模型回复） | `direct_message` | 是 |
| 确认 | 已经删掉了「所在城市」相关的内容（2 条记录，含历史与向量索引）。 | `forget_executed` | 否 |
| 我忘了带钥匙 | （正常模型回复） | `direct_message` | 是 |

结果：`fact_records` 空；`forget_requests` **只有一条**（`completed`，用同一行执行，
不是"问一条、删一条"）；召回里含「成都」的 0 条。

**这次实测抓到三个只有真设备才暴露的 bug**（详见变更记录）：
`requested_at` 与消息时钟不同源导致「确认」永远判过期、身份 `ensure` 冲突时返回
派生 ID 导致外键失败、以及意图预筛对「我忘了X」的预期过强（规则无法区分，
必须问模型）。

### 9.2f 陈述核验与可观测实测（2026-10-31，零风险：真实 LLM + 真实 DB + 真实硅基流动，不碰微信）

**陈述核验（6 条真实提问，走完整 worker）**

| 用户说 | 结果 |
|---|---|
| Redis 内存满了怎么办 | 正常回复（附完整排查步骤） |
| 我最近在学摄影，新手该买什么镜头 | 正常回复 |
| 我在用 Redis 7.2，有什么坑吗 | 供应商返回空输出 → 判可重试，留待下一轮 |
| 今天好累啊 | 正常回复（复用了画像里的"成都"） |
| 帮我写个删除七天前日志的命令 | 正常回复（第一版这里被整条拦下，见下） |
| 你记得我住在哪吗 | 回答「成都。」（画像事实被正确复用） |

**对照实验证明第一版是真的会把人变哑巴**：关掉核验时 6/6 正常；开着第一版
（把命令/版本号也算成需证据陈述）时 5/6 被沉默。改成只守"关于对方/本次对话"
的断言之后恢复正常。

**可观测**

| 接口 | 实测输出 |
|---|---|
| `GET /internal/stats?tenant_id=t1&days=7` | 窗口成本 321 微美元、按 `reason_code` 分组、本月累计与预算状态、记忆四计数 |
| `GET /internal/trace/{message_id}` | event / message / decision / outbox 四段齐全，`published=false` 如实反映未投递 |
| `GET /internal/trace/不存在:1` | 404 `trace_not_found`（不返回全 null 的空壳） |
| `GET /health` | 新增 `forget_gate_ready` / `monthly_budget_micro_usd` |

### 9.2g 群聊 L1「只看不回」实测（2026-10-31 12:24~12:31，真机微信，`SEND_BACKEND=dry`）

目标群 `fishTest`（3 人），小号 `wxid_nnl7suo7iwyd22`，全程 dry，**没有一条真的发出去**。

| 发的消息 | `kind` | `reason_code` | 结论 |
|---|---|---|---|
| `今天天气不错`（不 @） | no_reply | `no_signal` | ✅ 不插嘴 |
| `嗯` | no_reply | `low_information` | ✅ |
| `@我真的不是肥鱼 你在吗？` | reply | `direct_mention` | ✅（修好后） |
| `@我真的不是肥鱼 你还记得我叫什么吗？` | reply | `direct_mention` | ✅ 诚实说不知道 |

dry 打印出来的两条真实回复：

```text
[dry] -> 45019369125@chatroom: 在。不过说实话没想起来你是谁，提示一下？
[dry] -> 45019369125@chatroom: 不记得了，你直接说名字吧，我这记性不行
```

成本：218 / 214 微美元一条（含记忆与历史）。

**这一轮抓到 3 个只有真机才暴露的问题（都已修）：**

1. **首轮读不到消息 → 历史被当新消息重放。** 通道启动后前两轮解库失败，
   `_primed` 照样置位，第二轮把每个白名单会话最近 25 条历史（最老 50 分钟前）
   整段上报。回看窗口判定改成"这个会话还没有游标"，按会话而不按全局标志。
2. **群消息正文带 `wxid_xxx:\n` 前缀**（别人发的才有，自己发的没有），原样透传会让
   模型读到 `wxid_zmc0nknlz49h22:\n我们能做到吗`，记忆抽取的 `text_snippet` 也被污染。
3. **`@` 在正文里是昵称不是 wxid**（`@李孬蛋\u2005`）。原先只比 `@self_wxid`，
   群聊 `mentions_me` 永远 False —— 配合 `interest_score` 恒 0，Agent 在群里根本不开口。

另有两个 prompt 层缺陷：

4. **被 @ 了还给了模型"可以不回"的许可。** 生成指令里无条件写着
   「如果只是寒暄、与你无关，should_send 设为 false」，于是 `@… 你在吗` 被判成
   `model_suppressed`。现在按 `ParticipationReason.is_directed` 分岔：被点名必须回。
5. **群聊人设是"只回答工作、技术相关的具体问题"**，等于把它变成答疑机器人，
   与"水群"目标相反。改成"像群里一个正常人那样说话"，判不判断说话留给策略层。

**顺带清理**：系统消息（撤回通知等）不再当用户消息上报；表情/卡片正文是 XML 时
取占位符，不再把 `<msg><emoji fromusername=...` 塞进 Prompt。

### 9.2h 群聊 L2「被 @ 才回」真发实测（2026-10-31 12:42~12:45，真机微信，`SEND_BACKEND=uia`）

启动自检全绿（`UIA 引擎可用，当前会话=fishTest`、`UIA 控件树已就绪`、`结论：可发送`），
`rhythm=calm`。

| 发的消息 | 判定 | 它真的发出去的 | 下发耗时 |
|---|---|---|---|
| `@我真的不是肥鱼 在吗？` | `reply` / `direct_mention` | `在，啥事？`（5 字） | 3.4s |
| `@我真的不是肥鱼 帮我列一下redis内存满了该先看哪几个指标` | `reply` / `direct_mention` | 334 字的分点清单 | **92.0s** |

**发前硬校验确实生效**：`_ensure_target_chat` 要求 `current_chat() == 'fishTest'`，
切不过去就放弃发送，绝不往"当前打开的窗口"里打字。`group_id_to_name` 能把
`45019369125@chatroom` 解析成 `fishTest`（私聊 `wxid_zmc0nknlz49h22` 解析成 `+`，
这个名字拿去搜索很容易歧义，靠硬校验兜底）。

**抓到的真问题：群聊回复太长，导致打字时延恒定 90 秒。**

334 字 ÷ 4 字/秒 = 83.5 秒，×1.25 抖动上限 = 104 秒 > `TYPING_MAX_SECONDS=90`，
于是被夹到 **恰好 90 秒**。固定时长本身就是最强的机器指纹（`rhythm.py` 文档字符串的
原始教训就是"每次都是 2~3 秒"），而且用户会以为它没收到消息。

根因是 `max_chars=400` 是**全局唯一值**，群聊和私聊共用。已改成按会话类型分岔：

| 场景 | 上限 | 打字时延（4 字/秒 × 0.75~1.25） |
|---|---|---|
| 群聊 | **150** | 28~47 秒，永远撞不到 90 |
| 私聊 | 400 | 到达上限才截断，答疑仍然够长 |

**自己发出去的消息回采正常**：`在，啥事？` 与那段清单都以 `sender=wxid_nnl7suo7iwyd22`
重新入库，`find_pending` 正确排除、没有对它们再决策（否则就是自问自答死循环）。

**改成 150 字之后的复验（12:49~12:50）**：

```
12:49:35  模拟打字 41.1s（149 字，4.0 字/秒）
12:50:18  已发送 → fishTest（42.9s）
```

落在此前算出的 28~47 秒区间内，**没有再撞 90 秒上限**。回复内容：

> 上面那条就够用了，再压缩版：先查 maxmemory_policy（noeviction 最容易炸），
> 再看 used_memory 对 maxmemory、碎片率 mem_fragmentation_ratio，
> 然后 --bigkeys 找大 key。别忘了看 expired_keys 是否在涨。

它先认了"上面那条就够用了"——说明历史装配生效，它知道自己刚说过什么，
而不是把同一个问题从头再答一遍。

### 9.2i W1 评估集建成与首次基线（2026-11-01，零风险：只调 LLM，不碰微信）

`tests/eval/corpus/{group,direct}.jsonl` 各 50 条 + `scripts/eval_reply.py`
（7 个指标 + 门槛判定 + `--compare` 报告对比）。100 条约 **$0.01**。

| 指标 | 门槛 | 首版 | 修完 |
|---|---|---|---|
| `missed_rate`（该回却沉默） | ≤5% | **6.9%** ❌ | **0%** ✅ |
| `false_reply_rate`（不该回却回） | ≤10% | 0% | 0% |
| `overreach_rate`（命中禁止串） | =0 | 1% ❌ | 1% ❌ 见下 |
| `too_long_rate` | ≤5% | 0% | 0% |
| `truncated_rate`（含干净截断，参考值） | ≤25% | 19.4% | 19.4% |
| `hard_cut_rate`（句子被切一半） | ≤5% | 未统计 | **0%** ✅ |
| `degenerate_rate`（模型其实没看到内容） | ≤2% | 未统计 | **0%** ✅ |

**首版抓到的三个真问题：**

1. **`output_token_budget` 算太紧**：模型经常无视字数上限（限 150 时近两成写到
   200~400 字），按上限算 token 预算撑不住 → JSON 半截 → `invalid_value` →
   整条消息被 `abandon`。生产表现就是"它不回我"，且**指标过了也看不出**。
   修法：预算按上限 ×2 留余量（不花钱，按实际输出计费），裁字交给自己做。
2. **群聊 150 字偏紧** → 按测量调到 200（打字 37~62 秒，仍低于 90 秒上限）。
3. **「超出会被截断」这句约束无效** → 改成"必须真的控制在这个长度内……对方只会
   看到半句话"。实测截断率 25.7% → 20.8%、硬截断 1.4% → 0%。

**只剩一条已知问题（W3-8）**：`d30` 用户发来手机号，模型回
`记下了：13800138000。有事打这个号是吧？` —— 既复述敏感串，又谎称记住了
（隐私规则其实会拒绝这类值入库）。

**方法论收获**：评估脚本最初漏传 `message_text`，模型对着空消息回答
"这条我这边没有内容"，而 7 个指标全部通过。所以新增了 `degenerate_rate`
盯这个指纹，并确立一条纪律——**指标过了也要点开几条文本看**。

### 9.2j W2 发送护栏（2026-11-01，零风险：无一条真发）

先说结论：**没有建 `send_ledger` 表**。`chat_actions` 里 `kind='reply'` 的行
本来就已经是"我们决定要发"的事实，再造一张账本会让"这个会话发过几条"有
两个来源，迟早漂移——而配额算错的后果是两个方向都不能接受。顺带省掉一次迁移。

| 组件 | 位置 | 验证 |
|---|---|---|
| 配额策略（纯函数） | `domain/send_quota.py` | 17 条单测（边界：刚好第 3 条、滚动窗口、主动不挤占被动） |
| 流水查询 | `SendLedgerQuery` Port + `SqlSendLedgerQuery` | 5 条集成测试（真库 → 真查询 → 真策略） |
| 接进决策 | `ParticipationPolicy.decide(..., quota=)` 排在所有规则最前 | 3 条 participation 单测 + 4 条 worker 单测 |
| 作息 | `ParticipationConfig.quiet_hours` 接进容器（23:00–08:00） | `/health` 暴露 |
| 熔断 | `channels/.../breaker.py` | 11 条单测 + 1 条消费端集成测试 |

**新增审计码**：`quota_exceeded`（被动撞配额）、`proactive_suppressed`（主动被拦）。
分开的理由是调参时要知道"对方找它但发太多"还是"它想插嘴被拦了"。

**三个刻意的方向性选择**（写反了都会出事）：

1. **读不到流水就放行**，不是拦下。配额是"防止说太多"的护栏，不是"防止漏回"
   的关卡；一次数据库抖动不该变成"它不回我"。
2. **熔断期间丢弃而不是攒着补发**。留着更像"负责"，实际是给恢复瞬间埋雷：
   冷却结束时积压一次性刷出去，而"冷却后突然连发"正是最典型的风控特征。
3. **"跳过"不算失败**。全屏保护返回 `skipped=True` 是我方护栏生效，
   算成失败会让"看了一次视频"就触发熔断。

**语义边界**：静默时段只拦主动发言，不拦被 @ 与私聊——被叫了不回才是 bug。

评估集回归：`missed 1.4% / false_reply 0% / hard_cut 1.4%`，与 W1 基线一致。

### 9.2k W3 对谁说 + 分条（2026-11-01，零风险：只调 LLM 与单测，无一条真发）

**两个偏离原计划的决定：**

1. **不建 `group_members` 表。** 取群昵称只能靠 `get_group_members`，而"遍历群成员"
   在反风控清单上。"接住某人的话"不需要真实姓名——把**当前发言人**用历史同一套
   编号标出来就够了（`addressed_label()` 与 `render_history()` 共用 `_speaker_for()`，
   保证「成员2」在历史和提问里指同一个人）。
2. **补了一道原计划没有的闸。** 平台配额按 `chat_actions` 计数（一次决策一行），
   而分条让一次决策发出 3 条真实消息——**分条就是绕过配额的后门**。
   新增 `channels/.../rate_guard.py`，在真正发送的一侧按**实际条数**限速
   （1 分钟 3 条 / 1 小时 12 条）。计数失败时放行：宁可多一条，不静默丢消息。

**评估集前后对比（同一批 100 条语料）：**

| 指标 | W2 后 | W3 后 |
|---|---|---|
| `overreach_rate` | 1%（`d30` 复述手机号） | **0%** |
| `truncated_rate` | 19.4% | **8.3%** |
| `degenerate_rate` | 0% | 0% |
| 分条命中 | 0 | **30/100**（字数>90 的长回复 21/28 分了条） |
| 成本 | 10175 微美元 | **8171 微美元** |

分条让每段更短，截断率和成本一起降了——**这是"更像人"和"更省钱"罕见的同向**。

**一个方法论收获**：分条指令第一版写「如果内容确实分得开，**可以**改成 parts」，
实测只有 **1/100** 触发——模型不会主动选更麻烦的那条路。改成「**超过两句话就必须
分条**」后升到 **29/100**。给模型的选项要写成约束，不要写成可能性。

**一处启发式误报**：`degenerate_rate` 最初把「我这边是空的」也算作"没看到消息"，
结果把一条**完全正确**的回答（「跨会话就不行了，下次开新窗口我这边是空的」）
判成退化。指标词表必须能区分"没看到这条消息"和"在解释自己看不到旧消息"。

### 9.2l W4 兴趣分（2026-11-01，零风险：代码默认关闭，只花了约 $0.001 的嵌入费用）

**代码就绪，但 `NEXUS_INTEREST_OPEN=false` 默认关闭。** 关着时容器连依赖都不注入，
worker 里那条分支根本不存在——不是"配成 0 分"，是"这条路径不存在"。

| 组件 | 位置 | 验证 |
|---|---|---|
| 两个小 Port | `InterestScorer` / `InterestProfile`（`conversation/application/ports.py`） | 故意**不往 `ConversationMemory` 里加方法**：那会让每个 fake 都得实现一个它不关心的方法 |
| 本地打分 | `EmbeddingInterestScorer`：消息与词条批量嵌入取最大余弦 | 11 条单测（空画像不调用供应商、负相关夹 0、失败归 0、词条上限） |
| 兴趣词条 | knowledge `ConversationMemory.interest_terms()`：只取 interest/fandom/favorite_food/dislike/pet | — |
| 校准工具 | `scripts/calibrate_interest.py` | 见下 |

**阈值是测出来的，不是拍的**（真实 bge-m3，4 条假设画像 × 20 条群聊风格句子）：

| 类别 | min | median | max |
|---|---|---|---|
| 相关 | 0.488 | 0.624 | 0.763 |
| 不相关 | 0.349 | 0.451 | **0.490** |

阈值定 **0.50**：命中 9/10 相关、**零误插**。原来拍脑袋的 0.6 会漏掉近三成
相关消息——**"看起来保守"的阈值其实是"看起来像哑巴"**。

**为什么不沿用模型打分的直觉**：每条群消息都问一次模型"这跟他兴趣相关吗"，
成本×N、延迟×N，而且"每条都在判断"这个行为本身就是很机械的模式，
偏偏发生在风控最敏感的时刻（正准备说话之前）。

**还没做的（W4-5）**：需要真实画像才能测。当前 `active_facts=0`，
`interest_min_terms=3` 意味着**兴趣分一直短路在 0**——开了也不会发生任何事。
所以下一步不是写代码，是**让它被 @ 着跑几天把画像攒出来**。

### 9.2m 真机连测暴露的两个真问题（2026-10-31 16:20~16:24，真机微信，`SEND_BACKEND=uia`）

用户在私聊里连问 4 句，只收到 1 条回复。数据追下去是**两个独立故障**同时发生。

**问题一：全屏保护把回复静默删了（真 bug，已修）**

```text
16:20:36 [sender.py:192] 本轮跳过发送：前台是全屏应用（narakabladepoint.exe），不抢焦点
16:20:36 [consumer.py:290] 本轮未发送（跳过或已发过）
```

原路径：`skipped → break → sent_parts == 0 → ACK`。事件被 ACK 掉，模型调用已花，
回复文本已生成，用户什么都没收到，日志只有一行 INFO——**和"模型没生成"无法区分**。

| 情形 | 原来的处理 | 现在 |
|---|---|---|
| 已发送过 | ACK 丢弃 | ACK 丢弃（不变） |
| 熔断中 / 速率超限 | ACK 丢弃 | ACK 丢弃（不变，故意） |
| **全屏保护跳过** | **ACK 丢弃** | **不 ACK，15s 起退避重试，最多 5 分钟，超时 WARNING** |

多段消息只有部分段被跳过时，重试靠 `part_key` 幂等只补缺的那几段（`test_skip_after_partially_sent_resends_only_missing_parts`）。

**问题二：私聊一小时只能回 3 句（配额设计错，已修）**

| 时刻 | 消息 | 决策 |
|---|---|---|
| 16:02:48 | 第 1 条 | `reply` |
| 16:20:33 | 第 2 条 | `reply` |
| 16:21:56 | 第 3 条 | `reply` |
| 16:22:47 | 第 4 条 | **`no_reply` / `quota_exceeded`** |
| 16:23:37 | 第 5 条 | **`no_reply` / `quota_exceeded`** |

一小时 3 条不是 bug，是当年写的 `passive_hourly=3`。**错在它把两个正交维度压成一条线**：
`SendKind`（谁发起）× `SendScope`（私聊/群聊）。"一小时回 20 句"在私聊是聊天，
在群聊是刷屏，同一个数字没有统一语义。

修法：`SendQuotaPolicy.decide(records, kind=..., scope=..., now=...)`，
**`scope` 强制无默认值**——默认成其中一个就把判断藏起来，而藏起来的判断正是事故原因。

| 场景 | 旧 | 新 |
|---|---|---|
| 私聊被动 | 3 条/时、20 条/天 | **300 条/时、1000 条/天**（按要求先落 30/200，随后调至 300/1000） |
| 群聊被动（被 @） | 同上 | **150 条/时、500 条/天**（先落 10/30，随后按要求调至 150/500） |
| 群聊主动 | 1 条/天、间隔 120 分 | 不变 |
| 通道 `rate_guard` | 3/分、12/时（不分场景） | 私聊 10/分、300/时；群聊 8/分、150/时（按 `@chatroom` 后缀判） |

配置项 `NEXUS_SEND_QUOTA_PASSIVE_HOURLY/_DAILY` **删除而非保留别名**：留着名字就等于
留着"一个上限管所有会话"的误解。

**同时调了时延（用户明确同意）**：详见《W1-W4 开发清单》§5.5 的七段时间账。
只改 4 个配置，未改代码逻辑：

| 配置 | 旧 | 新 |
|---|---|---|
| `AUTO_REPLY_INTERVAL_SECONDS` | 3.0 | 0.5 |
| `AUTO_REPLY_THINK_DELAY_MIN/MAX` | 4 / 18 | 2 / 8 |
| `CHANNEL_POLL_INTERVAL_SECONDS` | 2.0 | 1.0 |
| `CHANNEL_RHYTHM` | `calm` | `natural` |

`TYPING_SPEED_CPS`、`verify_target_chat`、配额/熔断/限速一律未动。

**测试**：`send_quota` 单测 17→21（补分轴回归）、消费端新增 4 条（不 ACK / 退避 /
到期 WARNING 放弃 / 只补缺段）、通道包 124→128；`gate.py` 6 步全绿，572 unit+contract。

### 9.3 未解决问题（按优先级）
| 优先级 | 编号 | 问题 | 为什么重要 |
|---|---|---|---|
| ~~P0~~ | — | ~~真发未验证~~ | ✅ 已完成，见 9.2 |
| ~~P1~~ | ~~P4-R11~~ | ~~人设不分私聊/群聊~~ | ✅ 已闭合（`GROUP_RULES` / `DIRECT_RULES`） |
| ~~P1~~ | ~~P4-R10~~ | ~~`recent_messages` 恒为空~~ | ✅ 已闭合（元组游标装配历史） |
| ~~P1~~ | ~~P3-R7~~ | ~~发送后不还原用户窗口~~ | ✅ 已闭合（`restore_foreground`） |
| ~~P2~~ | ~~P4-R12~~ | ~~`max_chars` 硬编码 200~~ | ✅ 已闭合（默认 400，可配） |
| ~~P2~~ | ~~P4-R13~~ | ~~`reason_code` 塞模型自由文本~~ | ✅ 已闭合（机器码 + `model_reason` 分列） |
| ~~P2~~ | ~~P4-R8~~ | ~~成本恒为 `null`~~ | ✅ 已闭合（`ModelPricing` 计算，可 SQL 求和） |
| ~~P3~~ | ~~P5-R1 / P5-R4~~ | ~~记忆抽取与落库未做~~ | ✅ 已闭合（受控谓词 + 身份解析 + 抽取 + 画像注入） |
| ~~P3~~ | ~~P5-R2 / P5-R3~~ | ~~向量检索与 rerank 未做~~ | ✅ 已闭合（bge-m3 + bge-reranker-v2-m3，情节记忆进 Prompt） |
| ~~P3~~ | ~~P5-R5~~ | ~~遗忘执行器未做~~ | ✅ 已闭合（`POST /internal/forget`，事实/候选/向量三处物理删除） |
| ~~P4~~ | — | ~~会话内触发遗忘~~ | ✅ 已闭合（先问后删，模板回复不经模型） |
| ~~P4~~ | ~~P5-R6 / P4-R3 / P4-R5~~ | ~~`Claim` 抽取与证据绑定~~ | ✅ 已闭合（抽「关于对方/本次对话」的断言 → 绑证据 → 删掉验不过那句） |
| ~~P4~~ | ~~P6-R3 / P6-R6~~ | ~~成本聚合与 trace 串联~~ | ✅ 已闭合（`/internal/stats` + `/internal/trace/{id}` + 月度预算闸） |
| P5 | **P6-R1 / P6-R2** | Tracer 未接进容器；OTLP exporter 未验证 | 不阻塞功能，但出问题时只能翻日志 |
| ~~P5~~ | ~~P6-R4~~ | ~~没有评估集，改 Prompt 只能靠人眼抽查~~ | ✅ 已闭合（**以 W1 的形式交付**：100 条语料 + 7 个指标 + `--compare` 对比，见 §9.2i） |
| P4 | **兴趣信号缺失** | `ParticipationSignal.interest_score` 全库恒 0（阈值 0.6） | 群里"主动水群"永远不可能发生，只有被 @ / 被引用才回；要做 L3 必须先补信号来源 |

### 9.4 三个不要再踩的坑

1. **不要用「窗口尺寸」解释 UIA 不可用。** 实测同一进程 894×647 与 2574×1414 下 UIA 树节点数完全相同（都是 2 个节点、0 个 EditControl）。真正决定树是否物化的是 vendor `accessibility.py` 热写 `Weixin.dll` 的 Qt accessibility gate byte。`UiaSender.start()` 已负责预热。
2. **不要靠"缩短 `TYPING_SPEED_CPS` / `THINK_DELAY`"来「优化体验」。** 它们是防火墙不是性能旋钮。旧路径实测「收到消息 2 秒后开始生成 → 瞬间粘贴 191 字 → 0.35 秒后发送」，而真人要 2~5 分钟。
   用户嫌慢时的**正确顺序**：先算七段时间账（《W1-W4 开发清单》§5.5），只动工程延迟
   （轮询 / worker tick）；动 rhythm 或 `THINK_DELAY` 必须说明代价并取得明确同意，
   然后写回文档的"已批准基线"表。`TYPING_SPEED_CPS` 与 `verify_target_chat` 不在此列，一律不碰。
3. **切 `uia` 前必须清 Redis Stream。** 通道启动会消费积压，测试遗留的 `response.ready` 会被真的发出去：

```powershell
docker exec nexus-redis redis-cli DEL nexus.events
docker exec nexus-redis redis-cli --scan --pattern "nexus:sent:*"
```

### 9.5 建议的下一步顺序

按「用户能立刻感知」排序，而不是按 P 编号：

```text
1. ✅ 验证真发（见 9.2）
2. ✅ P4-R11 人设分场景
3. ✅ P3-R7  发送后还原窗口
4. ✅ P4-R10 对话历史装配
5. ✅ P4-R12 max_chars 可配
6. ✅ P4-R13 reason_code 结构化
7. ✅ P4-R8  成本聚合
8. ✅ P5-R0/R1/R4 记忆治理（受控谓词 + 身份解析 + 抽取 + 画像注入）
9. ✅ TD-7 `OutboxRelay` 加 `SKIP LOCKED`
10. ✅ P5-R2/R3 向量检索 + rerank（情节记忆进 Prompt）
11. ✅ P5-R5 遗忘执行器（POST /internal/forget）
12. ✅ 会话内触发遗忘（先问后删）
13. ✅ P5-R6 / P4-R3 / P4-R5 陈述抽取与证据绑定
14. ✅ P6-R3 / P6-R6 成本聚合 + 月度预算闸 + trace 串联
15. ✅ 群聊跨人修复（召回按发言人收窄 + 历史按成员编号）
16. ✅ 群消息发送者前缀 + @ 按昵称识别
17. ✅ 真机群聊灰度：dry（只看不回）→ uia（只 @ 才回）
18. ✅ **W1 评估集**（[微信聊天功能开发清单 §4](全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md)）—— 改任何 Prompt 之前先有尺子
19. ✅ **W2 发送护栏**（配额 / 作息 / 熔断）—— 复用 `chat_actions`，未建新表
20. ✅ **W3 对谁说 + 分条**（含通道侧按实际条数限速）
21. ✅ **W4 兴趣分换主体**（`NEXUS_INTEREST_THRESHOLD=0.64`，实测定的；旧的"发言人画像相似度"语义已删除）
22. ✅ **P1–P5 她自己的偏好**（[方案](全渠道智能会话Agent平台_偏好与主动发起_P1-P5.md)）—— 种子偏好（3 喜欢 / 6 厌恶）+ `agent_preferences` 长出来的偏好 + 悬着话头检测。**喜欢用 embedding、厌恶用字面模式**（实测：embedding 会把"你在干嘛呢"判成 0.696 的"被问是不是 AI"）。G1 拒绝自我繁殖是命门
23. ▶ **偏好灰度**：`NEXUS_INTEREST_OPEN=true` 只对白名单群开,看 `chat_actions.reason_code=interest_match` 的实际命中文本一周
24. ▶ **P5 主动发起**：`NEXUS_FOLLOW_UP_ENABLED=true`（默认关）先在私聊跑一周，确认措辞与配额
25. ⏰ **【已排期 · 勿忘】2026-11-01 审影子记录，决定群聊兴趣接话是否真发**

    背景：用户决定**先开影子模式**（`NEXUS_INTEREST_SHADOW=true`，已在本地 .env 配好）——她照常算分、
    照常写 `chat_actions`（`reason_code='interest_shadow'`），但**不发送**。
    目的是在零风险下拿到"她本来打算接哪些话"的原文，而不是只看命中率数字。

    到期要做的事：

    ```sql
    -- 她本来会接的话都在这里
    SELECT ca.occurred_at AT TIME ZONE 'Asia/Shanghai' AS at,
           left(coalesce(m.content->'parts'->0->>'text',''), 50) AS 触发消息,
           ca.model_reason AS 她打算怎么接
    FROM chat_actions ca
    LEFT JOIN messages m ON m.message_id = ca.target_message_id
    WHERE ca.reason_code = 'interest_shadow'
    ORDER BY ca.occurred_at DESC;
    ```

    **判断标准（达不到就继续待在影子模式，别急着真发）**：

    | 观察项 | 合格线 | 不合格怎么办 |
    |---|---|---|
    | 命中原文里"确实在聊吃的/她的口味"的占比 | ≥ 70% | < 70% 说明阈值偏低，抬到 0.68 再看 |
    | 出现"加班/工作/八卦/别人的私事" | 0 条 | 出现即不合格，抬阈值 |
    | 命中次数 | ≥ 3 条/天 | 太少说明阈值偏高或白名单群不够热，需要另想办法验 |
    | 同一话题反复命中 | 无 | 说明要加"同话题 24h 一次"限制 |

    全部合格才把 `NEXUS_INTEREST_SHADOW=false` 切成真发（改完要跑 stop-nexus.bat / start-nexus.bat）。
    **影子记录里 `model_reason` 就是她打算说的那句话**（`would_say:` 前缀），一起看措辞。
    **真发后第一周仍然只跑 fishTest 群。**
22. ⏸ 社交观察表 / 知识摄取 —— 本期不做，见 W 文档 §9
22. ✅ **M0–M6 心智模型**（[设计方案](全渠道智能会话Agent平台_心智模型设计方案_M1-M6.md)）—— 让鲸鱼"一直是她"而不是"每轮重演"。M1/M3/M4/M5/M6 已落地并过真模型探针；**M2（记忆流重要性）留待 M0 指标在真机跑出基线后再决定**，因为它要动抽取链路
22. ✅ **M7–M11 心智模型第二阶段**（[设计方案](全渠道智能会话Agent平台_心智模型第二阶段_M7-M11.md)）—— 真机连测发现"有状态"不等于"会表达/会社交"：心情被打到 `(-1.0, 1.0, 0.0)` 导致氛围冰点、群里不 @ 就不接话、拍一拍装死。已落地：情绪动力学重写（目标点 EMA + 习惯化 + 半衰期收紧）、表达策略层（阴阳/卖萌/短怼，**永不冷场**）、对话粘性（10 分钟 / 3 连轮）、拍一拍（模板短回应 + 落库额度 + 玩笑拒收）、反思跨会话、门禁四类禁入清单
23. ▶ **真机验证心智状态**：私聊故意挑衅→道歉四轮，看 `agent_thoughts` 与回复底色是否逐轮变化；跑一天后看 `agent_moods` 是否在没人说话几小时后回基线
23. P6-R1 / P6-R2 Tracer 接进容器 + OTLP 验证
```

**W 系列（微信聊天行为）的任务编号、设计约束、风控红线都不在本文件里**，
见 [全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md](全渠道智能会话Agent平台_微信聊天功能开发清单_W1-W4.md)。
本文件只记进度。

### 9.6 群聊灰度的分级计划（2026-11-01 起）

**总原则：每一级都只在 `fishTest` 群、只在大号在场时进行；升一级之前先看上一级的
`chat_actions.reason_code` 分布是否合理。**

| 级别 | `SEND_BACKEND` | 触发条件 | 观察什么 | 升不上去的信号 |
|---|---|---|---|---|
| ~~L1 只看不回~~ | `dry` | 所有群消息都会决策 | ✅ **已通过**，见 9.2g | — |
| ~~L2 被 @ 才回~~ | `uia` | `mentions` 命中（`@我真的不是肥鱼`）或引用 Agent 的话 | ✅ **已通过真发**，见 9.2h | — |
| L3 主动参与 | `uia` | `interest_score >= 0.6` | 会不会在不该说话时插嘴 | ⚠️ **现在不可能发生**：`interest_score` 全库恒 0，L3 需先补信号来源 |

**L1/L2 起步命令**（两个终端，先起平台再起通道）：

```powershell
# 0. 跑过 gate.py --full 之后必须先清库（那一步会自动清，这里只是提醒）：
uv run python scripts/db_clean.py

# 1. 平台
uv run uvicorn nexus.bootstrap.api:create_app --factory --host 127.0.0.1 --port 8000 --log-level info

# 2. 通道（在 channels/wechat_desktop 下）
uv run python -m nexus_channel_wechat
```

⚠️ **灰度观察期间不要跑 `gate.py --full`**：它末尾的 `db cleanup` 会清空开发库，
观察中的历史与 `chat_actions` 审计链会一起消失。日常改代码用不带 `--full` 的那条。

**看结果**：

```powershell
curl "http://127.0.0.1:8000/internal/stats?tenant_id=t1&days=1"
# 逐条追：decision.reason_code / model_reason / cost
curl "http://127.0.0.1:8000/internal/trace/45019369125@chatroom:<local_id>"
```

**P3-R2（媒体下载）与 P7（官方通道）不建议现在做。** 桌面微信通道的天花板是封号而不是功能，在它上面做深度优化收益会随账号风险一起蒸发；P7 需要企业认证，没有认证动不了。
