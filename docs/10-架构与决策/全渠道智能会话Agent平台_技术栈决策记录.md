# 全渠道智能会话 Agent 平台：技术栈与运行单元决策记录

> 文档性质：决策记录（ADR 汇总）  
> 关联文档：《开发设计思路与工业级架构原则》《可靠开源组件选型与渐进替代方案》《部署架构设计思路》  
> 作用：把已确认的技术决策、否决理由、复核条件固化下来，作为后续设计、编码和评审的基线  
> 状态：P0 基线（2026-10-30）  
> 修订规则：任何一条决策被推翻，必须在本文件追加新的 DR 并写明触发原因，不得直接改写历史决策

---

## 0. 一句话结论

```text
Python 单栈
+ 契约先行（Canonical Event 定义一次）
+ 本地容器化运行（Docker Desktop / WSL2）
+ 渠道通道进程隔离（微信桌面通道例外，跑宿主机）
+ 模型全托管 API（LLM 走 DeepSeek 官方，向量与语音走硅基流动，无本地 GPU 依赖）
+ PostgreSQL + pgvector 作为唯一事实源
```

---

## 1. DR-001 主语言：Python 单栈

**决策**：平台核心、Agent 运行时、渠道适配器统一使用 Python 3.12。不引入第二种业务语言。

**依据**：

1. Python 在本项目中已是既成事实：本地模型（BGE / FunASR / IndexTTS）、已验证的微信桌面通道（`wechatauto`）只存在 Python 实现。选 .NET 不是换语言，而是多一门语言。
2. LangGraph 以 Library 形态提供 Agent 编排（见选型文档第 4 节）。平台核心若用 .NET，必须额外维护一个 Python Agent Worker 服务来承载它——先付出混合成本，再额外付出桥接成本。
3. 平台差异化能力（Identity / Consent / Policy / World State / Current Fact / Audit）的复杂度在状态机与事务，不在语言表达力。真正的风险在策略与 Prompt 的反复试错，Python 迭代成本最低。
4. 负载特征为 IO 密集（等模型 API、等数据库、等通道），CPU 密集型工作（文档解析、模型推理）已被拆分到独立运行单元，.NET 的吞吐优势不构成决策依据。
5. Ports & Adapters 边界已明确，选错语言的影响被限制在单个运行单元内，可局部重写。

**否决方案**：

| 方案 | 否决理由 |
|---|---|
| .NET 原生实现核心 | 需要 Python 侧车承载 LangGraph / 模型 / 桌面通道，形成双栈，收益低于成本 |
| 双栈平均分摊业务逻辑 | 两套 CI、两套依赖供应链、跨语言调试，小团队运维成本增加约 30%~40%，且无对应收益 |
| Go / Node 作为核心 | 在 AI 编排生态与桌面自动化上均无优势 |

**复核触发条件**（满足任一即重新评审）：

- 出现明确的 Windows 企业集成硬需求（AD / Exchange / IIS 宿主 / 桌面客户端分发）；
- API 网关层需要单机 5000+ 持久连接，且 Python 压测不达标；
- 团队主力技术栈变为 .NET 且规模扩大。

**允许 .NET 出现的唯一位置**：Web Console 或 BFF 层。核心业务、策略、通道、数据模型不得下沉到第二门语言。

---

## 2. DR-002 运行单元与语言边界

**决策**：以运行单元（process）而非逻辑模块作为部署与语言边界。

| 运行单元 | 语言 | 形态 | 依赖 |
|---|---|---|---|
| platform-api | Python | 容器 | PostgreSQL、Redis |
| agent-worker | Python | 容器 | LangGraph、模型 API |
| channel-desktop-wechat | Python | **宿主机进程**（不进容器） | Windows 会话、微信客户端 |
| channel-official-* | Python | 容器 | 公网 HTTPS 回调 |
| web-console | TypeScript | 容器 / 静态 | platform-api |
| postgres + pgvector | — | 容器 | — |
| redis | — | 容器 | — |
| entry-gateway（云） | — | 宿主 | 隧道、TLS |

**硬约束（须写入 CI 检查）**：

1. 核心不得 import 任何 `channel/*` 代码；
2. 渠道适配器不得访问平台数据库，只能通过 Canonical 契约通信；
3. 渠道适配器、worker 不得依赖进程内全局状态，工作状态必须进入 Redis 或数据库；
4. 契约（`contracts/`）是唯一真源，Python 类型由 Schema 生成，禁止手写重复定义。

---

## 3. DR-003 开发与部署形态

**决策**：开发与自用运行全部容器化在本地完成；云服务器只承担公网入口、隧道和备份。

**现状与证据**：

- 云服务器为腾讯云轻量应用服务器（lhins）：4 核 / **4 GB 内存** / 40 GB 系统盘 / 3 Mbps / 无 GPU / Windows Server 2025 中文版。
- 实测空闲内存占用 **2818 MB**，系统盘已用 39%。

内存账目（最小平台）：

```text
Windows Server 2025 空闲              2800 MB
PostgreSQL（shared_buffers 256M）      500 MB
Redis（maxmemory 200M）                120 MB
platform-api                           512 MB
agent-worker                          1024 MB
------------------------------------------------
合计                                  4956 MB  >  4096 MB
```

结论：**该机型在数学上无法承载平台核心**，与调优无关。同等 4C4G 在 Linux 下系统仅占约 300 MB，可完整运行上述服务。

同时：Docker Desktop 不支持 Windows Server；Linux 容器需 WSL2，依赖嵌套虚拟化，轻量应用服务器通常不开放。因此该机型不具备容器化能力。

**决策内容**：

```text
本地 RTX 4080 主机（Win11 / 32GB / 1TB）
├─ Docker Desktop（WSL2 后端）
│  ├─ postgres + pgvector
│  ├─ redis
│  ├─ platform-api
│  ├─ agent-worker
│  └─ web-console
└─ 宿主机进程（唯一例外）
   └─ channel-desktop-wechat

腾讯云 4C4G（Windows Server 2025）
└─ 公网入口 / TLS 终结 / 隧道中转 / 异地备份
   ❌ 不安装 Docker、不安装微信、不承载平台核心
```

**运行参数**：

- WSL2 资源上限：`memory=16GB`、`processors=8`、`swap=8GB`（`%USERPROFILE%\.wslconfig`）。
- 容器内存限额：postgres 768M、redis 256M、platform-api 512M、agent-worker 1G。
- 代码放置于 WSL 文件系统内并使用 Remote-WSL 编辑，禁止从 `/mnt/c` bind mount 运行 Python 项目。
- 数据卷备份：定时 `pg_dump` 到 Windows 盘，再同步到云服务器。

**演进条件**：官方渠道（企业微信 / 微信客服 / 公众号）落地且可独立在线后，platform-api、agent-worker、postgres、redis 可整体迁移至 Linux 云主机，compose 文件不改。桌面通道永远留在 Windows 节点。

---

## 4. DR-004 模型接入：全托管 API，按能力分供应商

**决策**：P0 阶段不部署本地推理。所有模型能力通过 HTTP Provider 接入，**按能力分配供应商**：LLM 走 DeepSeek 官方，Embedding / Rerank / ASR / TTS 走硅基流动（SiliconFlow）。两者均为 OpenAI 兼容协议，切换只改 `base_url` 与模型 ID。

| 能力 | Port | 首选实现 | 降级 / 备选 |
|---|---|---|---|
| 对话 / 推理 / 参与判定 | `ILlmProvider` | DeepSeek 官方 `deepseek-flash` | 硅基流动的 DeepSeek 副本 |
| 视觉（图片理解） | `IVisionProvider` | DeepSeek 官方 `deepseek-flash`（原生 Vision） | 硅基流动 VL 系列 |
| Embedding | `IEmbeddingProvider` | 硅基流动 `BAAI/bge-m3` | 本地 BGE-M3（远期） |
| Rerank | `IRerankerProvider` | 硅基流动 `BAAI/bge-reranker-v2-m3` | 本地 BGE Reranker |
| ASR | `IAsrProvider` | 硅基流动 SenseVoice | 本地 FunASR / Qwen3-ASR |
| TTS | `ITtsProvider` | 硅基流动 CosyVoice2（含音色克隆、方言、情绪控制） | IndexTTS 降为离线/私有化场景备选，不再作为 P0 候选 |

> 具体模型 ID、价格与配额以供应商控制台为准。决策记录不锁定具体型号，只锁定"经 Provider 接入"这一约束。

### 4.1 定价与选择依据（`deepseek-flash`，官方定价页 2026-10）

| 项目 | 低谷价 | 高峰价 |
|---|---|---|
| 输入（缓存命中） | $0.003 / 1M | $0.006 / 1M |
| 输入（缓存未命中） | $0.15 / 1M | $0.30 / 1M |
| 输出 | $0.60 / 1M | $1.20 / 1M |
| 并发上限 | 2500 | |

- 高峰时段（北京时间）：工作日 09:00–12:00、14:00–18:00；其余时段及全部周末、节假日均为低谷价。
- 微信活跃高峰（晚间、周末）落在低谷区间，正常使用时按半价计费。
- **`deepseek-flash` 支持 Vision，`deepseek-v4-pro` 不支持**；视觉能力必须走 `deepseek-flash`。

### 4.2 上下文缓存：必须命中的硬约束

缓存命中价仅为未命中的 1/50，因此 Prompt 拼装顺序被固定：

```text
固定前缀（可命中缓存）
├─ 系统规则 / 人格核心
├─ 工具与输出格式定义
└─ 稳定的品牌与安全约束

变动后缀（不得前置）
├─ 记忆召回结果
├─ 近期消息
└─ 本轮决策上下文
```

禁止将时间戳、随机 ID、本轮摘要放入前缀区，否则缓存永不命中。

### 4.3 成本与配额治理

| 项 | 约束 |
|---|---|
| 模型 ID | 全部配置化，禁止硬编码进业务代码 |
| 记账维度 | 按 `provider × model × 能力` 记录 token、延迟、请求数 |
| 预算 | 设置月度预算与阈值告警，超限降级到低成本路径 |
| 免费额度 | 不把免费额度写进容量规划；免费档限流会直接表现为线上 429 |
| 计费单位 | TTS 按输入文本 UTF-8 字节计费；联网检索按请求计费（$0.75 / 千次） |
| 币种 | DeepSeek 官方为美元计价，硅基流动为人民币计价，均需充值余额 |

**收益**：

- P0 无 GPU 依赖，容器拓扑与资源规划简化一半；
- 4080 保持空闲，可推迟模型本地化决策；
- 与选型文档"模型供应商不绑定"原则一致，替换只换 Adapter；
- 双供应商互为降级路径，同时验证 Port 抽象是否真正生效。

**必须落实的工程要求**：

1. **模型版本锁定**：每个向量记录 `model_id` + `model_revision` + `dimension`；不同模型向量禁止混用（选型文档第 11 节）。
2. **限流与重试**：Provider 层统一实现超时、指数退避、并发上限、失败降级。
3. **成本可观测**：每次调用记录 token 用量与延迟，接入 OpenTelemetry。
4. **提示词与版本解耦**：Prompt 版本号独立于模型版本记录。
5. **不可用降级路径**：LLM 不可用时保留规则式应答与"暂不可用"话术，不得静默失败。

**风险与缓解**：

| 风险 | 缓解 |
|---|---|
| 供应商锁定 | 所有调用走 Port，Adapter 可替换；不使用供应商专有扩展字段 |
| 配额 / 限流 / 涨价 | 记录用量基线；保留第二家 Provider 配置位 |
| 数据合规（消息内容出境/出域） | 自用阶段接受；商业化前必须重新评估，并评估私有化部署路径 |
| 模型版本静默升级导致向量漂移 | 写入时记录 revision，检索前校验；升级走双索引迁移 |
| 高峰时段成本翻倍 | 非实时任务（摘要固化、记忆巩固、评估）调度到低谷时段执行 |

---

## 5. DR-005 数据底座与阶段裁剪

**决策**：P0 只使用 PostgreSQL + pgvector 与 Redis；RAGFlow、Cognee、Langfuse 后置。

| 组件 | P0 | 原因 |
|---|---|---|
| PostgreSQL + pgvector | ✅ 立即 | 唯一事实源，必须从第一天存在 |
| Redis | ✅ 立即 | 事件流、幂等键、短期状态 |
| RAGFlow | ⏸ 后置 | Linux 容器 + 十几 GB 内存，本地可跑但复杂度不必要；P0 用 pgvector + 自研 chunk 管线 |
| Cognee | ⏸ 后置 | 记忆图谱需先有 Memory Governance 与 Candidate→Verified 流程 |
| Langfuse | ⏸ 后置 | P0 先用 OpenTelemetry + 结构化日志，避免过早引入第二套系统 |

**边界**：后置不等于放弃。对应 Port（`IDocumentKnowledgeEngine`、`IMemoryKnowledgeEngine`、`IAgentObservability`）在 P0 阶段就必须定义好接口签名，Adapter 后补。

**多租户**：P0 为单租户使用，但**所有表结构从第一天保留 `tenant_id` / `workspace_id`**，代码层不做多租户隔离逻辑。避免后期大改 Schema。

---

## 6. DR-006 微信通道分两段

| 阶段 | 通道 | 承载位置 | 定位 |
|---|---|---|---|
| P0 | 个人微信桌面自动化 | 本地 Windows 宿主机进程 | 高风险边缘适配器，仅自用 |
| P1 | 企业微信自建应用（未认证可用） | 容器 / 云 | 首个官方回调通道，验证 Canonical 链路 |
| P2 | 微信客服 / 认证服务号 | 容器 / 云 | 对外扩大使用的正式通道 |

**个人微信通道必须满足的工程约束**（继承自现有 demo 的实践教训）：

1. 独立进程，崩溃或版本失效不影响平台核心；
2. 主动出站连接云端或本机 platform-api，不要求入站端口；
3. 明确的发送三态语义：`sent` / `failed` / `skipped`，禁止把"疑似成功"当成功；
4. 版本自检：启动时校验微信版本、UIA 锚点、密钥提取可行性，失败即拒启并告警；
5. 版本锚点表外置为数据文件，不得散落在源码常量中；
6. 发送前的前台占用体检、目标会话硬校验、落库回读确认必须保留。

**合规声明**：个人微信桌面自动化违反《微信软件许可及服务协议》，存在封号风险。仅用于自用与效果验证，不得作为对外商业产品或多租户平台的正式渠道，不得对外承诺可用性。

---

## 7. DR-007 消息中间件：不引入 Kafka / 独立 MQ

**决策**：继续用 Redis Streams 作为事件传输层，**不引入** Kafka、RabbitMQ、NATS JetStream。

### 为什么现在不需要

关键不在「Redis 够不够强」，而在 **Transactional Outbox 已经把 MQ 降级为可替换的传输层**：

```text
业务写入 ──同一事务──> outbox 表（PostgreSQL，真相在这里）
                          │
                    OutboxRelay        ← 唯一的 MQ 接缝
                          │
              Redis Streams │ Kafka │ RabbitMQ │ NATS
                          │
                   ResponseConsumer
```

由此得到两个结论：

1. **Redis 挂掉不丢数据**。outbox 行留在 PG 里堆积，Redis 恢复后 relay 自动补投
   （已实测：Redis 重启后 XLEN 从 1 继续涨到 2，relay 自动重连）。
   所以不需要 Kafka 的持久化日志来兜底。
2. **换 MQ 只改一个类**。`OutboxRelay` 的 `_claim_batch` 与投递目标是全部接缝，
   用例层与领域层零改动。因此「现在不换」不会造成将来迁移困难。

### 量级对比

| 维度 | 当前需求 | Kafka 的现实门槛 |
|---|---|---|
| 事件量 | 每天数百~数千 | 每秒数千以上 |
| 消费者 | 1 个通道实例 | 多团队 / 多语言 |
| 保留期 | 投完即弃（秒级） | 天级、任意位点重放 |
| 部署 | 单机 4C4G | 3 broker + KRaft + 分区规划 + 监控 |
| 资源 | Redis 占 512MB 上限 | 每 broker 建议 6GB+ page cache |

在 4C4G 上跑单节点 Kafka：**没有高可用，等于用运维复杂度换一个能力相近的东西**。

### Redis Streams 已覆盖的能力

| 能力 | 状态 |
|---|---|
| at-least-once | ✅ PEL + XACK |
| 消费者组 | ✅ 多实例分摊 |
| 阻塞读低延迟 | ✅ |
| 持久化 | ✅ AOF + RDB + volume |
| 任意位点重放 | ❌ 但不需要——World State 重建是从 **PG 事件表**重放，不经 MQ |
| 十万级吞吐 | ❌ 远未触及 |

### 切换触发条件（满足任一即重新评估）

1. 单个 channel instance 事件量 **> 1000 条/秒**；
2. 需要**跨天重放事件流**做审计或回填（注意：状态重建走 PG，不走 MQ）；
3. 出现**第二个独立团队/语言**消费同一事件流；
4. Redis 成为实测瓶颈（CPU / 内存 / 网络持续打满）。

到那时**优先评估 NATS JetStream** 而非 Kafka——本场景是「低吞吐多消费者」，
不是「高吞吐日志管道」。

### 配套的运维要求（已落地）

- Redis 必须 `--maxmemory-policy noeviction`。用 `allkeys-lru` 会在内存压力下
  静默驱逐未消费的 stream 消息和 `nexus:sent:*` 幂等键，前者丢响应、后者重复发消息。
  **宁可让 outbox 在 PG 里堆积，也不要悄悄丢。**
- outbox 是唯一真相源，任何情况下不得清空（除测试环境）。

---

## 8. 硬约束清单（违反即视为架构缺陷）

```text
1  核心不得 import 渠道实现
2  渠道不得访问平台数据库
3  不得直连第三方组件内部数据库（RAGFlow / Cognee / Langfuse）
4  不得把 Dify Workspace 当作 Tenant
5  不得让模型决定权限、范围、工具副作用与记忆写入
6  不得把"检索到"等同于"可以说"（Scope 与 Disclosure 分离）
7  不得在未记录 model_revision 的情况下写入向量
8  不得使用进程内全局状态作为工作状态
9  不得在生产路径上使用未固定版本的模型权重或镜像
10 不得在微信个人号通道上承诺可用性 SLA
```

---

## 9. 未决事项

| 事项 | 现状 | 影响 |
|---|---|---|
| 域名与 HTTPS | 暂无，暂不需要 | 官方渠道回调与远程 Console 访问的前置条件 |
| ASR / TTS 是否进入 P0 | 供应商已定（硅基流动），功能排期待定 | 若进入 P0，需先验证语音接口的稳定性与成本 |
| 首个官方通道选型 | 倾向企业微信自建应用 | 无企业主体时可先跑通回调机制 |
| 本地模型本地化的时机 | 取决于托管 API 成本与效果 | 影响 4080 的使用与 compose 拓扑 |

---

## 10. 决策摘要

| ID | 决策 | 状态 |
|---|---|---|
| DR-001 | Python 单栈，.NET 仅可出现于 Console/BFF | 已定 |
| DR-002 | 以运行单元为语言与部署边界，契约唯一真源 | 已定 |
| DR-003 | 本地容器化，云 4C4G 仅入口/隧道/备份 | 已定 |
| DR-004 | 模型全托管 API：LLM 与视觉走 DeepSeek 官方 `deepseek-flash`，向量/重排/语音走硅基流动；P0 无 GPU | 已定 |
| DR-005 | P0 仅 PG+pgvector+Redis，其余组件后置但先定 Port | 已定 |
| DR-006 | 微信通道两段式，个人号定位为高风险边缘适配器 | 已定 |
| DR-007 | 不引入 Kafka/独立 MQ：Outbox 已把 MQ 降级为可替换传输层；切换触发条件见 §7 | 已定 |


## 备选组件与复议条件

沿用 DR-004、DR-005、DR-007 的模型、数据和消息边界。只有现有方案出现可复现的能力或负载缺口，才评估替换成本、数据可迁出性、故障回退和许可证。组件逐项比较及官方来源见 [选型调研原稿及许可证清单](../90-归档/可靠开源组件选型与渐进替代方案_不含DAM（原稿）.md)。
