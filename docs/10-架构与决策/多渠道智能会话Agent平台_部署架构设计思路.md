# 全渠道智能会话 Agent 平台：部署架构设计思路

> 文档性质：部署思想与运行关系说明  
> 文档边界：说明逻辑模块、运行单元、部署节点、通信关系、资源隔离和演进原则；不描述开发步骤、实施排期、首期裁剪或具体安装操作  
> 可行性约束：整体架构必须能够在单台 Windows RTX 4080 主机上完整运行，同时允许未来演进为混合或分布式部署

---

## 1. 部署设计目标

部署设计需要同时满足：

1. 平台核心不依赖具体渠道；
2. 渠道故障不影响其他渠道和 Agent Core；
3. GPU 模型故障不影响管理、数据和渠道连接；
4. Web Console 关闭不影响 Agent 继续运行；
5. 单机部署与混合部署使用相同逻辑架构；
6. 从单机迁移到多节点时不重写核心业务；
7. 数据、模型、渠道和控制面的安全边界清晰；
8. 支持监控、备份、恢复、降级和容量扩展。

---

## 2. 产品形态与部署对象

```text
Headless Agent Platform
├─ Web Console
├─ Web Chat / Channel Simulator
├─ Platform API
├─ Agent Worker
├─ Channel Gateway / Adapters
├─ GPU Model Host
├─ PostgreSQL + pgvector
├─ Redis / Event Stream
├─ Media Storage
└─ Observability Stack
```

这些名称首先代表运行职责，不表示每项必须使用单独服务器。

---

## 3. 三层映射关系

### 3.1 逻辑模块

回答“能力属于哪个领域”：

```text
Identity
Conversation
Agent Runtime
Memory
Knowledge Graph
Retrieval
Policy
Tools
Observability
```

### 3.2 运行单元

回答“哪些程序独立运行”：

```text
platform-api
agent-worker
web-console
channel-adapter-*
gpu-model-host
postgres
redis
observability-collector
```

### 3.3 部署节点

回答“运行单元放在哪种计算环境”：

```text
Browser / Client
Application Node
Database Node
Channel Node
GPU Model Node
External Model Provider
```

关键关系：

```text
逻辑模块 ≠ 独立服务
独立服务 ≠ 独立服务器
```

部署架构应允许多个运行单元共置，也允许根据资源、故障域和安全要求拆分。

---

## 4. 控制面、数据面和执行面

### 4.1 Control Plane

负责配置和治理：

```text
Web Console
Management API
Agent Configuration
Channel Configuration
Model / Tool Configuration
Policy / Consent / Approval
Trace / Evaluation / Audit
```

Control Plane 不承担渠道实时消息和耗时推理主链路。

### 4.2 Data Plane

负责实时事件流转：

```text
Channel Adapter
Channel Event API
Inbound Queue
Agent Worker
Outbound Queue
Channel Renderer
```

Data Plane 即使在 Web Console 不可用时仍应继续运行。

### 4.3 Model Execution Plane

负责模型推理：

```text
Model Gateway
External LLM / Vision API
GPU Model Host
TTS / ASR / Embedding / Reranker
GPU Scheduler
```

### 4.4 Persistence Plane

负责状态和证据：

```text
PostgreSQL
pgvector
Redis
Media / Object Storage
Backup Repository
```

### 4.5 Observability Plane

负责：

```text
Trace
Metric
Log
Audit
Health Check
Alert
Evaluation Result
```

---

## 5. 运行单元职责

### 5.1 platform-api

提供：

- Management API；
- Conversation API；
- Channel Event API；
- Event Subscription API；
- 认证、授权、限流和请求校验。

平台 API 是边界层，不直接承载 GPU 模型，也不应把完整耗时 Agent 流程放在 HTTP 请求线程中执行。

### 5.2 agent-worker

承载：

- Agent Runtime；
- Conversation World State；
- 身份解析；
- 参与决策；
- Query Planner；
- Memory / Graph / Retrieval；
- Tool Orchestration；
- Output Policy。

逻辑上保持模块化，物理上允许共置在一个运行单元中。

### 5.3 web-console

提供管理控制台、Web Chat 和 Channel Simulator。Web Chat 通过 Web Adapter 进入统一事件链路，不绕过 Channel Gateway。

### 5.4 channel-adapter-*

每个 Adapter 负责：

- 平台认证与连接；
- Webhook、WebSocket、轮询或本地客户端事件；
- 原始消息转 Canonical Event；
- Canonical Response 转平台消息；
- 媒体上传下载；
- 平台速率、错误码、游标和重连；
- 本地幂等与发送确认。

Adapter 不直接访问内部业务表和模型。

### 5.5 gpu-model-host

统一托管本地 GPU 模型和调度：

```text
ASR
TTS
Embedding（按需）
Reranker（按需）
GPU Scheduler
Model Health / Warmup / Unload
```

### 5.6 PostgreSQL + pgvector

作为权威业务和事实存储，保存：

- 身份、授权和范围；
- 原始事件与证据；
- 当前状态；
- 分层记忆；
- 图谱事实和关系；
- Trace 元数据和审计；
- 向量索引。

如将来引入图数据库，其应作为可重建查询投影，而不是第二个权威事实主库。

### 5.7 Redis / Event Stream

用于：

- Inbound / Outbound Event Stream；
- 工作记忆和短期状态；
- 幂等键；
- 分布式锁；
- 限流和自治预算；
- GPU 任务队列；
- 短期缓存。

---

## 6. 通信关系

### 6.1 同步通信

适合：

- 管理查询；
- 健康检查；
- Conversation API；
- 内部模型调用；
- 低延迟无副作用查询。

可使用 REST、SSE、WebSocket 或内部 RPC。

### 6.2 异步通信

适合：

- 渠道入站事件；
- Agent 耗时处理；
- 出站发送；
- TTS、ASR 和批量 Embedding；
- 记忆候选处理；
- 图谱投影；
- Trace 和评估事件。

```text
Inbound Adapter
→ Event API
→ Immutable Event Store
→ Inbound Stream
→ Agent Worker
→ Outbound Stream
→ Outbound Adapter
```

### 6.3 幂等和消息语义

外部消息建议按“至少一次接收 + 业务幂等”设计。关键对象包含稳定的 `event_id`、`message_id` 和 `idempotency_key`。

工具执行、出站发送和记忆写入均应具有可重复检测能力。

---

## 7. GPU 资源隔离

GPU 模型与普通应用具有不同生命周期和故障模式，因此应独立托管。

```text
Agent Runtime
→ Model Gateway
→ GPU Model Host
→ GPU Scheduler
   ├─ ASR
   ├─ TTS
   ├─ Query Embedding
   └─ Batch Re-indexing
```

设计要求：

- 模型 OOM 不应导致 Platform API 或 Channel Adapter 退出；
- 支持模型健康检查和重新加载；
- 支持优先级和并发限制；
- TTS/ASR 失败时可降级；
- 模型和应用可独立升级；
- GPU Host 可以与应用共机，也可以迁移到独立节点。

---

## 8. 单机部署模型

完整平台必须能够共置在单台 Windows RTX 4080 主机：

```text
Windows RTX 4080 Host
├─ Web Console / Web Chat
├─ Platform API
├─ Agent Worker
├─ Channel Adapters
├─ GPU Model Host
├─ PostgreSQL + pgvector
├─ Redis
├─ Media Storage
└─ Observability Collector

External
├─ DeepSeek API
└─ Vision API
```

单机部署只是物理共置，不改变逻辑边界。各运行单元仍使用标准接口、事件和独立配置，避免形成只能在同一进程运行的隐式耦合。

---

## 9. 混合部署模型

```text
Application / Data Environment
├─ API Gateway
├─ Platform API
├─ Agent Worker
├─ Web Console
├─ PostgreSQL + pgvector
├─ Redis
├─ Media Storage
└─ Official API Channel Adapters

Windows GPU / Desktop Channel Node
├─ Desktop-dependent Channel Adapter
├─ GPU Model Host
├─ TTS / ASR
└─ Node Watchdog

External Providers
├─ LLM API
└─ Vision API
```

混合部署主要用于隔离：

- 桌面客户端依赖；
- GPU 资源；
- 公网入口；
- 数据库和持久化；
- 平台渠道故障域。

应用节点与 Windows 节点之间应使用受保护的内部网络、双向认证或短期凭据，并限制可调用 API。

---

## 10. 分布式演进原则

从单机演进到多节点时，核心业务代码原则上不变化。需要预先保证：

- 服务地址和凭据外部配置；
- 不依赖进程内全局状态；
- 工作状态存入 Redis 或数据库；
- 媒体使用受控文件服务或对象存储；
- 数据库迁移版本化；
- Adapter 不直接查询核心业务表；
- 模型通过 Gateway 调用；
- 事件包含 Trace ID、Scope 和幂等键；
- 每个运行单元可独立健康检查。

只有在实际吞吐、团队边界、资源争用或故障隔离需求出现后，才拆分独立服务。工业化不等于服务数量多。

---

## 11. 数据与存储部署原则

### 11.1 PostgreSQL

作为 Source of Truth，优先确保一致性、备份和可恢复性。

### 11.2 pgvector

作为 PostgreSQL 内的语义检索索引。向量必须记录模型和版本。模型升级使用新索引迁移，不能混合不同向量空间。

### 11.3 Redis

保存可重建的短期状态和事件流，不作为唯一长期事实源。

### 11.4 媒体存储

图片、语音、文件和模型生成音频应与数据库元数据分离，并具有：

- 内容哈希；
- MIME 和大小校验；
- 权限和保留期；
- 病毒或恶意内容扫描接口；
- 清理和删除机制；
- 来源和派生关系。

### 11.5 备份

需要覆盖：

- 数据库；
- 媒体；
- 配置和 Secret 引用；
- Prompt、Schema 和策略版本；
- 模型清单与校验信息。

恢复能力应通过恢复验证，而不是只确认备份任务成功。

---

## 12. 网络和安全边界

建议划分：

```text
Public Edge
├─ Reverse Proxy / API Gateway
└─ Official Webhooks

Application Network
├─ Platform API
├─ Agent Worker
└─ Channel Services

Data Network
├─ PostgreSQL
├─ Redis
└─ Media Storage

Model Network
├─ GPU Model Host
└─ Model Gateway

Management Network
├─ Web Console
└─ Observability / Audit
```

原则：

- 数据库和 Redis 不直接暴露公网；
- 渠道凭据和模型密钥使用 Secret 管理；
- 内部 API 也需要身份和权限；
- 不同 Tenant/Workspace 在数据查询和缓存键中隔离；
- 生产 Trace 不记录完整 Secret 和不必要敏感正文；
- 工具节点使用最小权限和出站网络限制。

---

## 13. 可观测与运维关系

统一使用 Trace ID 串联：

```text
Channel Receive
→ Event Persist
→ Queue
→ Agent Decision
→ Retrieval
→ Model / Tool
→ Output Policy
→ Queue
→ Channel Send
```

监控至少覆盖：

- API 延迟和错误；
- 队列积压和消费延迟；
- 渠道连接和发送失败；
- 数据库连接与查询；
- GPU 显存、模型状态和推理延迟；
- LLM Token、费用和限流；
- 检索和图谱耗时；
- 降级触发；
- 跨范围拦截和安全策略命中。

运维控制面不应成为实时数据面的单点依赖。

---

## 14. 高可用与容灾思想

高可用能力按故障域设计：

```text
渠道故障域
模型故障域
应用故障域
数据故障域
网络故障域
外部供应商故障域
```

故障处理原则：

- 单渠道断线不影响其他渠道；
- GPU 节点离线时关闭本地多模态，保留文本能力；
- 外部 LLM 不可用时进入受限模式；
- Redis 故障不得造成长期事实丢失；
- 数据库不可用时停止写记忆和依赖历史事实的回答；
- 出站发送失败进入有限重试或死信；
- 所有恢复过程保持幂等。

---

## 15. 容量和伸缩维度

平台容量不应只按用户数估算。主要维度包括：

```text
每秒入站事件
并发活跃会话
平均上下文与检索候选量
LLM 调用并发和 Token
向量与全文索引规模
图谱实体、事实和路径规模
媒体容量和保留期
TTS / ASR 时长与并发
渠道速率限制
Trace 与审计保留量
```

不同运行单元可以独立扩展：

- Channel Adapter 按渠道实例；
- Agent Worker 按队列分区；
- GPU Model Host 按模型和 GPU；
- Retrieval 按查询负载；
- PostgreSQL 按数据与读写压力；
- Web Console 作为无状态前端扩展。

---

## 16. 机器资源原则

### 本机可运行约束

整体系统应支持在以下等级的单台开发主机共置运行：

```text
Windows 11 Pro
现代 8 核以上 CPU
32GB～64GB RAM
NVIDIA RTX 4080 16GB
NVMe SSD
稳定网络
```

建议资源方向：

```text
GPU
├─ TTS 常驻
└─ ASR 按需

CPU / RAM
├─ Agent Runtime
├─ Embedding
├─ PostgreSQL + pgvector
├─ Redis
├─ Channel Adapters
└─ Observability
```

该配置是工程建议，不是所有模型统一公布的硬性最低要求。实际资源取决于所选模型版本、精度、并发、上下文、媒体保留和索引规模。

---

## 17. 部署架构决策摘要

1. Web Console 是控制面，不是 Agent Runtime；
2. Web Chat 是标准渠道，不绕过统一事件；
3. Platform API 是边界，不直接托管 GPU 模型；
4. 事件流是耗时处理的主链路；
5. Agent Worker 保持模块化单体，真实需求驱动拆分；
6. Channel Adapter 可按平台要求独立部署；
7. GPU Model Host 与应用生命周期解耦；
8. PostgreSQL 是事实主库；
9. Redis 保存事件流和可重建短期状态；
10. 单机和混合部署使用相同逻辑架构；
11. 控制面故障不阻塞实时数据面；
12. 故障时减少能力，不猜测缺失证据。

---

## 18. 结论

推荐部署形态是：

```text
Headless Agent Runtime
+ Web Console
+ Web Chat / Channel Simulator
+ Platform API
+ Agent Worker
+ Pluggable Channel Adapters
+ Independent GPU Model Host
+ PostgreSQL / pgvector / Redis
+ Observability Plane
```

部署设计的关键不是一开始使用多少服务器，而是保证职责、状态、数据和故障边界清晰。平台可以完整运行在一台本地 RTX 4080 主机上，同时保持迁移到混合或多节点部署的能力。

判断部署架构是否可靠，应关注：

- 单个组件故障是否会拖垮全部系统；
- 是否存在只有单机才能工作的隐式状态；
- 渠道、模型和数据是否真正解耦；
- 消息是否可恢复且不重复执行；
- 敏感数据和凭据是否有清晰边界；
- 监控是否能够串联一次完整请求；
- 数据是否可备份并真实恢复；
- 扩展是否由实际负载驱动，而不是为了形式上的“微服务化”。
