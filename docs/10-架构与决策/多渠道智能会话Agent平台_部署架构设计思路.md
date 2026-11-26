# 部署拓扑与容量边界

桌面微信通道需要交互式 Windows 会话；平台与数据服务的部署资源单独核算。公网、GPU 与分布式拓扑是容量增长时的设计选项。4C4G 环境的操作顺序与恢复检查见 [部署手册](../30-交付与运维/全渠道智能会话Agent平台_开发环境部署步骤_腾讯云4C4G.md)。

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


## 设计来源与验证

[部署架构设计思路](../90-归档/部署架构设计思路（原稿）.md)。
