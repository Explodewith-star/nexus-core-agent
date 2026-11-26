# 全渠道智能会话 Agent 平台：可靠开源组件选型与渐进替代方案

冻结于 2026-11-26。保留旧章节编号及当时的判断。[现行入口](../10-架构与决策/全渠道智能会话Agent平台_技术栈决策记录.md) · [章节迁移对照](README.md)。

> 文档性质：开源技术选型与替代边界说明  
> 关联文档：《全渠道智能会话 Agent 平台：开发设计思路与工业级架构原则》  
> 目标：为各逻辑能力匹配成熟、可靠、允许在相应许可证条件下商用的开源组件，并通过 Ports & Adapters 保留后续自研替换能力  
> 重要声明：本文是工程选型建议，不构成法律意见。商用、私有化交付或 SaaS 上线前，必须对固定版本、模型权重、Docker 镜像、字体素材、插件和完整依赖树进行许可证审查。
> 范围说明：本方案不包含平台文档服务之外的独立资产管理系统，也不依赖任何外部资产管理项目。文档读取、解析、检索、创建、修改、版本、权限和审计均作为本平台的 Content & Document Plane 能力设计。

---

## 1. 总体策略

平台不应在开始阶段从零实现所有通用基础能力，也不应把整个产品建立在某一个开源平台的内部代码和数据库之上。

推荐策略：

```text
平台差异化能力        自研并长期掌控
成熟通用能力          优先复用可靠开源项目
第三方开源组件        通过自定义接口和 Adapter 隔离
权威业务数据          保存在平台自己的数据模型中
专业组件内部数据      由组件自行管理
未来替换              保持接口不变，更换 Adapter
```

### 1.1 必须自研和掌控的能力

这些能力决定平台的产品边界、数据治理和长期竞争力：

```text
Canonical Event / Canonical Response
Channel SDK 与渠道能力协议
Tenant / Workspace / Scope
跨平台 Identity Resolution
Consent / Retention / Disclosure Policy
Conversation World State
参与决策与 Autonomy Budget
Current Fact 与事实版本管理
Memory Governance
Output Policy Gate
Document Change Set、版本控制与写入审批
平台领域模型及审计链
```

### 1.2 适合优先复用的能力

```text
Agent 状态编排
文档解析和 RAG
Embedding 与 Reranker
知识图谱构建和图向量检索
LLM Trace 与评估
TTS 与 ASR
全文和向量数据库
事件流与对象存储
```

---

## 2. 选型准入标准

一个组件进入正式候选清单前，至少检查：

### 2.1 工程成熟度

- 官方仓库持续维护；
- 有清晰文档、版本或发布记录；
- 有测试、Issue 和安全响应机制；
- 可自行部署，不强制依赖唯一云服务；
- 提供稳定 API、SDK、CLI、MCP 或协议边界；
- 数据可以导出或重建；
- 具备合理的故障和升级路径。

### 2.2 商业许可

优先级：

```text
第一优先：MIT / Apache-2.0 / BSD 等宽松许可证
第二优先：清晰的 Open Core，核心功能满足需求
谨慎采用：修改版开源许可证、商标限制、多租户限制
避免作为核心底座：许可证不清晰或商业使用需逐案授权
```

### 2.3 架构可替换性

- Agent Core 不直接访问组件内部数据库；
- 不依赖组件私有数据结构作为平台领域模型；
- 通过 Platform Port 调用；
- 外部资源使用映射 ID；
- 支持双写、重建、迁移和回滚；
- 组件不可用时存在降级路径。

---

## 3. 推荐组合总览

```text
自研平台核心
├─ FastAPI / 自有 Platform API
├─ Canonical Event / Response
├─ Identity / Consent / Scope
├─ Conversation World State
├─ Current Fact / Memory Governance
├─ Participation / Autonomy Policy
└─ Output Policy / Audit

优先复用的开源能力
├─ LangGraph Library       Agent Runtime / 状态编排
├─ RAGFlow                 文档解析、索引、RAG 与引用
├─ Cognee                  记忆图谱与图向量实验
├─ Langfuse OSS            LLM Trace、Prompt 与评估
├─ PostgreSQL + pgvector   事实主库和向量索引
├─ Redis Streams           事件流和短期状态
├─ BGE-M3                  Embedding
├─ Qwen3-ASR / FunASR      ASR
└─ IndexTTS                TTS，需单独审查自定义模型许可

可选验证工具
└─ Dify                    低代码 Workflow、知识库和产品体验验证
```

---

## 4. Agent Runtime：LangGraph Library

### 推荐定位

```text
参与决策工作流
Query Planner
检索与证据编排
工具调用
Human-in-the-Loop
失败恢复
状态化长流程
```

### 为什么适合

LangGraph Library 提供图式状态编排，适合把确定性代码节点与模型节点组合成可追踪流程。平台可以在其上实现自己的 FastAPI、队列、状态存储和权限。

### 许可边界

LangGraph 核心仓库使用 MIT License。使用时需要保留版权和许可证声明。

不要因为 Library 使用 MIT，就默认相关托管平台、Agent Server、CLI 生成的所有运行时或商业服务也具有同样许可证。正式选型应锁定具体包、版本和 LICENSE。

### 集成接口

```python
class IAgentRuntime:
    async def invoke(self, request): ...
    async def resume(self, execution_id, approval): ...
    async def get_state(self, execution_id): ...
```

```text
IAgentRuntime
├─ LangGraphRuntimeAdapter
└─ FutureNativeRuntimeAdapter
```

### 不应交给 LangGraph 的能力

- 平台租户和权限；
- 渠道协议；
- 事实发布规则；
- Consent；
- 文档写审批；
- 最终 Output Policy。

### 采用结论

**推荐作为 Agent 编排库采用，但不把整个平台绑定到专有部署服务。**

---

## 5. 文档解析与 RAG：RAGFlow

### 推荐定位

```text
PDF / Word / PPT / Excel 等文档摄入
OCR 与版面/结构解析
Chunking
全文和向量索引
Rerank
知识库检索
原文引用
文档问答
```

### 为什么适合

RAGFlow 聚焦文档理解和 RAG，是高成本、通用性强、重复自研收益较低的能力。可以作为 Content & Document Plane 里的 Document Knowledge Engine。

### 许可边界

RAGFlow 主仓库使用 Apache License 2.0。商用时需要遵守许可证、版权、NOTICE 和修改说明等义务，并继续检查其镜像和依赖组件。

### 集成接口

```python
class IDocumentKnowledgeEngine:
    async def ingest(self, document_ref, options): ...
    async def search(self, query, scope, filters): ...
    async def get_evidence(self, evidence_id): ...
    async def delete_index(self, document_id): ...
```

### 平台仍需自研

```text
文档权限和租户范围
文件版本和 ETag
文档创建与修改
Change Set
审批、共享和删除策略
文档元数据、分类和生命周期
文档写操作审计
```

### 与平台文档能力的边界

```text
Platform Document Service
= 文件元数据、版本、权限、分类、归档和写操作审计

RAGFlow
= 文档解析、索引、检索和引用

Agent Runtime
= 意图理解、权限编排、检索规划和操作治理
```

RAGFlow 只作为文档知识引擎，不作为原始文件和文档权限的权威系统，也不应直接修改平台文档主数据。

### 采用结论

**推荐作为文档解析和 RAG 引擎采用，文档写入、版本、权限和元数据治理由平台统一实现。**

---

## 6. 长期记忆与知识图谱：Cognee

### 推荐定位

```text
对话和文档的实体关系抽取
知识图谱构建
图谱 + 向量检索
本体实验
长期记忆验证
MCP 记忆服务
```

### 为什么适合

Cognee 的能力方向与平台中的 Memory Engine、Knowledge Graph Builder 和 Graph/Vector Retrieval 接近，适合验证长期记忆及图谱效果。

### 许可边界

Cognee 主仓库使用 Apache License 2.0。商用时需要保留许可证和版权等声明，并检查所配置的模型、图数据库和插件许可证。

### 集成接口

```python
class IMemoryKnowledgeEngine:
    async def ingest_verified_memory(self, memory): ...
    async def retrieve(self, query, scope, filters): ...
    async def build_graph(self, verified_items): ...
    async def forget(self, memory_id): ...
```

### 正确数据流

```text
原始消息
→ 平台 Memory Policy
→ 候选事实
→ 身份、权限、冲突和时间验证
→ Verified Memory
→ Cognee 建图和检索
```

检索时：

```text
Cognee 返回候选证据
→ 平台 Scope 与 Disclosure Policy
→ Evidence Verification
→ Agent Context
```

### 不应交给 Cognee 的能力

- 第三方陈述是否可成为事实；
- 跨群和跨租户权限；
- 当前事实发布；
- 删除和披露政策；
- 群聊自治；
- 最终事实冲突裁决。

### 采用结论

**推荐作为记忆图谱引擎和实验底座采用，但平台必须保留 Memory Governance 和 Current Fact 主权。**

---

## 7. LLM 可观测与评估：Langfuse OSS

### 推荐定位

```text
LLM Trace
Prompt 版本
模型调用
Token、费用和延迟
工具和检索步骤
人工评分
Dataset 与基础评估
```

### 许可边界

Langfuse 采用 Open Core：仓库中企业目录之外的主要内容使用 MIT Expat，企业目录使用单独许可。部分企业能力可能需要商业许可证。

因此必须按功能核对 OSS 与 Enterprise 边界，不能只依据项目首页的“开源”描述。

### 集成接口

```python
class IAgentObservability:
    async def start_trace(self, context): ...
    async def record_span(self, trace_id, span): ...
    async def record_score(self, trace_id, score): ...
    async def finish_trace(self, trace_id): ...
```

```text
IAgentObservability
├─ OpenTelemetryAdapter
├─ LangfuseAdapter
└─ CompositeAdapter
```

### 必须独立保留的平台审计

```text
Consent 变更
身份合并和拆分
记忆删除
文档写入和分享
管理员操作
策略发布
跨范围拦截
高风险工具执行
```

这些应进入平台自己的 Audit Log，不完全依赖 Langfuse。

### 采用结论

**推荐使用 OSS Trace 和评估能力，同时保留 OpenTelemetry 与平台审计，避免治理能力被付费功能锁定。**

---

## 8. 低代码原型和 Workflow：Dify

### 推荐定位

```text
快速体验 Agent Studio
Prompt 和 Workflow 验证
知识库体验
工具调用验证
Web App / API 原型
产品交互参考
```

### 许可边界

Dify 使用带额外条件的修改版 Apache 2.0：许可证允许一般商业使用，但对基于其源码运营多租户环境有限制；使用其前端时不能移除或修改指定 Logo 和版权信息，除非获得相应授权。

### 为什么不建议作为正式公共平台底座

我们的目标本身包含多租户、全渠道、白标管理台和自有治理模型，这些与 Dify 的附加许可及内部架构边界存在潜在冲突。

### 推荐使用方式

```text
Dify 独立部署
→ 用于 Workflow 和知识库实验
→ 通过其公开 API/MCP 与平台可选集成
→ 成熟流程逐步迁移到自有 LangGraph Runtime
```

不得：

- 直接修改其内部数据库；
- 将 Dify Workspace 直接当作平台 Tenant；
- 未审查许可就白标 Dify 前端；
- 将核心身份、Consent 和审计托管给 Dify。

### 采用结论

**推荐作为实验和低代码工作流工具，不建议作为未来多租户公共平台源码底座。**

---

## 9. 事实主库与向量索引：PostgreSQL + pgvector

### 推荐定位

```text
Identity / Consent / Scope
Conversation 元数据
Current Fact
Memory Governance
Temporal KG 权威事实
Policy / Audit
全文检索
Vector Index
External Resource Mapping
```

### 设计原则

- PostgreSQL 作为 Source of Truth；
- pgvector 是查询索引，不是事实本身；
- Redis 不作为唯一长期事实源；
- 如引入 Neo4j，Neo4j 是可重建 Query Projection；
- 不允许两个数据库同时作为同一事实的权威源。

### 采用结论

**推荐作为平台核心数据底座长期采用，不需要以“未来必须自研数据库”为目标。**

---

## 10. 事件流和短期状态：Redis Streams

### 推荐定位

```text
Inbound / Outbound Event Stream
Working Memory
Idempotency Key
Rate Limit
Autonomy Budget
GPU Task Queue
Short-lived Cache
Distributed Lock（谨慎使用）
```

### 设计边界

- 长期事实先写权威存储；
- 事件消费支持幂等；
- 消费失败具有重试与死信策略；
- 重要任务不能只依赖易丢失的临时缓存；
- 更换消息中间件时 Agent Core 不改变。

### 接口

```python
class IEventBus:
    async def publish(self, topic, event): ...
    async def subscribe(self, topic, handler): ...
    async def dead_letter(self, event, error): ...
```

### 采用结论

**推荐作为本平台事件流和短期状态组件。是否未来替换 RabbitMQ 或 Kafka，由真实负载决定。**

---

## 11. Embedding：BGE-M3

### 推荐定位

```text
聊天情节记忆向量
线程摘要向量
用户偏好向量
文档 Chunk 向量
查询向量
```

### 设计要求

- 通过 `IEmbeddingProvider` 调用；
- 保存模型名、模型版本和向量维度；
- 不同模型生成的向量不得混用；
- 升级时使用双索引迁移；
- 检索前执行 Tenant、Workspace、Conversation、Sensitivity 等元数据过滤；
- 对专有词、版本和错误码结合全文检索。

### 许可要求

代码和模型权重可能存在独立许可证。采用前必须核对具体模型卡及固定 Revision，不能只看调用库许可证。

### 采用结论

**推荐作为首选 Embedding 候选，但必须锁定具体权重版本并完成模型卡许可审查。**

---

## 12. Reranker：BGE Reranker 系列

### 推荐定位

```text
全文 + 向量候选统一重排
文档证据重排
长期记忆候选重排
```

### 使用边界

Reranker 只改善相关性排序，不负责权限、事实确认和时间有效性。排序前完成硬权限过滤，排序后仍需 Evidence Verification。

### 采用结论

**推荐作为检索质量增强组件，按真实评估结果决定是否启用。**

---

## 13. ASR：Qwen3-ASR 或 FunASR

### 推荐定位

```text
群聊语音转写
音频文件转写
语言/方言识别
时间戳或强制对齐（按所选能力）
```

### 许可边界

Qwen3-ASR 代码仓库使用 Apache License 2.0；模型权重应继续以具体模型卡的许可证为准，代码许可证不能自动代表权重许可证。

FunASR 如作为候选，也应对具体代码版本、模型权重和依赖分别审查。

### 接口

```python
class IAsrProvider:
    async def transcribe(self, audio_ref, options): ...
```

### 采用结论

**Qwen3-ASR 可作为优先候选，FunASR 作为中文语音工具链备选；最终通过真实语音评估和权重许可确定。**

---

## 14. TTS：IndexTTS

### 推荐定位

```text
角色化中文语音输出
音色克隆
情绪和语速表达
```

### 重要许可风险

IndexTTS 当前使用自定义的 bilibili Model Use License，而不是标准 MIT 或 Apache-2.0。许可中存在针对特定月活和上一年度收入规模的额外授权条件。

因此：

- 可作为个人和内部效果验证候选；
- 对外商用前必须审查当前 LICENSE、模型权重、衍生作品定义和规模条件；
- 不应把声音克隆样本的授权问题与模型许可证混为一谈；
- 需保留可替换的 `ITtsProvider`；
- 商业平台不能把 IndexTTS 视为无条件免费商用组件。

### 接口

```python
class ITtsProvider:
    async def synthesize(self, text, voice_profile, options): ...
```

```text
ITtsProvider
├─ IndexTtsAdapter
├─ AlternativeOpenTtsAdapter
└─ CloudTtsAdapter
```

### 采用结论

**适合先验证效果，但列为“许可需专项审查”的候选，而不是无条件正式商用底座。**

---

## 15. 文档读写 Connector

### 推荐复用

读取和搜索侧可复用：

```text
RAGFlow
SharePoint / OneDrive 官方 API 或 MCP
对象存储 SDK
Git API
Confluence / Notion 官方 API
```

### 必须自研的统一接口

```python
class IContentConnector:
    async def search(self, query, scope, filters): ...
    async def get_metadata(self, document_id): ...
    async def read(self, document_id, version=None): ...

class IDocumentActionTool:
    async def create(self, change_set): ...
    async def update(self, change_set, etag): ...
    async def move(self, request): ...
    async def share(self, request): ...
    async def delete(self, request): ...
```

### 工业边界

- 读取与写入权限分离；
- 写入使用 Change Set；
- 使用版本、ETag 或内容哈希做并发控制；
- 删除、覆盖、共享、降级敏感标签等需要更高审批；
- 所有文档写操作必须经过平台统一的 Document Service 和 Policy Engine。

### 采用结论

**读取、解析和搜索优先复用；文档写入、权限、版本和审计由平台统一治理。**

---

## 16. Channel Adapter

### 可复用内容

不同渠道可采用：

- 官方 Bot SDK；
- 官方 Webhook/WebSocket API；
- 成熟社区 SDK；
- 平台专用开源 Adapter。

### 必须自研的公共层

```text
Canonical Event
Canonical Response
Channel Capability
Identity Mapping
Idempotency
Rate Limit
Error Mapping
Outbound Confirmation
```

### 选择原则

- 官方接口优先；
- 明确许可证和维护状态；
- 不让第三方 Adapter 直接访问 Agent Core 数据库；
- 非官方个人账号协议视为高风险边缘适配器；
- 单个 Adapter 可随时停用，不影响平台核心。

### 采用结论

**平台协议自研，具体渠道 SDK 和连接实现尽量复用。**

---

## 17. OpenTelemetry

### 推荐定位

```text
跨服务 Trace Context
HTTP / DB / Queue / Model Span
Metrics
Logs Correlation
Service Health
```

OpenTelemetry 作为中立标准层，可以与 Langfuse、Prometheus、Grafana 或其他后端组合。

### 采用结论

**推荐作为平台级可观测标准长期采用。**

---

## 18. Port 与 Adapter 设计

平台核心只依赖接口：

```text
IAgentRuntime
IMemoryKnowledgeEngine
IDocumentKnowledgeEngine
IEmbeddingProvider
IRerankerProvider
IAsrProvider
ITtsProvider
IVisionProvider
IAgentObservability
IEventBus
IContentConnector
IDocumentActionTool
IChannelAdapter
```

外部项目通过 Adapter 实现：

```text
LangGraphRuntimeAdapter
CogneeMemoryAdapter
RagFlowDocumentAdapter
LangfuseObservabilityAdapter
BgeEmbeddingAdapter
QwenAsrAdapter
IndexTtsAdapter
RedisEventBusAdapter
```

禁止：

```text
Agent Core 直接查询 RAGFlow 内部数据库
Agent Core 直接修改 Cognee 图存储
Agent Core 将 Dify Workspace 当作 Tenant
渠道 Adapter 直接读写记忆表
Langfuse 作为平台唯一审计库
```

---

## 19. Source of Truth 与外部映射

### 平台自己的 PostgreSQL 保存

```text
Agent / Channel / Identity / Consent
Conversation / Current Fact
Memory Governance Metadata
Policy / Audit
Document Operation
External Resource Mapping
```

### 外部组件保存

```text
RAGFlow     文档解析和检索索引
Cognee      图谱及记忆检索结构
Langfuse    LLM Trace 和评估数据
Dify        实验 Workflow 和原型配置
```

映射表示例：

```text
internal_resource_id
provider_type
provider_instance_id
external_resource_id
provider_version
sync_status
last_synced_at
```

---

## 20. 逐步替代原则

替换不应以“最终所有代码都必须自己写”为目标，而应根据以下原因触发：

```text
许可证不适合目标商业模式
外部组件无法满足权限和数据边界
性能或稳定性不达标
升级频繁破坏兼容性
关键数据不可迁移
功能成为核心差异化能力
维护成本高于自研
供应链或安全风险不可接受
```

替换流程：

```text
定义统一 Port
→ 保留现有 Adapter
→ 开发新 Adapter 或 Native Engine
→ 双写或 Shadow Read
→ 使用评估集比较
→ 灰度切换
→ 保留回滚
→ 停用旧系统
```

---

## 21. 推荐采用分级

### A 级：推荐作为正式基础组件候选

```text
LangGraph Library
RAGFlow
Cognee
PostgreSQL + pgvector
Redis Streams
OpenTelemetry
Qwen3-ASR（代码与权重分别审查）
```

### B 级：推荐采用，但需确认 OSS/Enterprise 功能边界

```text
Langfuse OSS
```

### C 级：推荐用于原型和工作流实验

```text
Dify
```

原因：修改版许可证包含多租户和前端品牌条件，不建议直接作为公共多租户平台源码底座。

### D 级：效果候选，但必须专项许可审查

```text
IndexTTS
```

原因：自定义模型使用许可证，不属于无条件的标准宽松开源许可。

---

## 22. 许可证治理清单

每次引入或升级组件，记录：

```text
component_name
repository_url
version_or_commit
license
notice_required
source_modification
commercial_restrictions
multi_tenant_restrictions
branding_restrictions
model_weight_license
dataset_license
container_dependencies
approved_by
reviewed_at
```

发布物应包含：

- THIRD-PARTY-NOTICES；
- 相应 LICENSE 与 NOTICE；
- 修改声明；
- SBOM；
- 固定镜像 Digest；
- 模型权重版本和校验值；
- 许可证审查记录。

---

## 23. 推荐技术组合

```text
自研 Platform Core
├─ FastAPI
├─ Canonical Event / Channel SDK
├─ Identity / Consent / Scope
├─ Conversation World State
├─ Current Fact / Memory Governance
├─ Participation / Autonomy Policy
└─ Output Policy / Audit

复用组件
├─ LangGraph Library       Agent Runtime
├─ RAGFlow                 Document RAG
├─ Cognee                  Memory / Knowledge Graph
├─ Langfuse OSS            LLM Observability
├─ OpenTelemetry           Platform Observability Standard
├─ PostgreSQL + pgvector   Source of Truth / Vector
├─ Redis Streams           Event Bus / Working State
├─ BGE-M3                  Embedding
├─ BGE Reranker            Rerank
├─ Qwen3-ASR / FunASR      ASR
└─ IndexTTS                TTS candidate with license review

实验工具
└─ Dify                    Workflow / Product Prototype
```

---

## 24. 最终建议

合理的开源复用并不会削弱平台自主性。真正需要自主掌控的是：

```text
平台协议
身份和权限
当前状态
事实治理
记忆治理
知识使用边界
输出和工具安全
渠道体系
审计和产品体验
```

而文档解析、Embedding、基础图谱构建、Agent 编排库、Trace UI、TTS 和 ASR 等通用能力，可以优先使用可靠开源实现。

推荐长期原则：

> 不复制粘贴第三方源码形成大杂烩，不直接依赖第三方内部数据库；通过 Port 接入成熟组件，以平台自己的领域模型和治理规则为中心，在许可证、稳定性或差异化需求出现时逐步替换。

---

## 25. 官方来源与许可证入口

- LangGraph：<https://github.com/langchain-ai/langgraph>
- LangGraph License：<https://github.com/langchain-ai/langgraph/blob/main/LICENSE>
- RAGFlow：<https://github.com/infiniflow/ragflow>
- RAGFlow License：<https://github.com/infiniflow/ragflow/blob/main/LICENSE>
- Cognee：<https://github.com/topoteretes/cognee>
- Cognee License：<https://github.com/topoteretes/cognee/blob/main/LICENSE>
- Langfuse：<https://github.com/langfuse/langfuse>
- Langfuse License：<https://github.com/langfuse/langfuse/blob/main/LICENSE>
- Dify：<https://github.com/langgenius/dify>
- Dify License：<https://github.com/langgenius/dify/blob/main/LICENSE>
- Qwen3-ASR：<https://github.com/QwenLM/Qwen3-ASR>
- Qwen3-ASR License：<https://github.com/QwenLM/Qwen3-ASR/blob/main/LICENSE>
- IndexTTS：<https://github.com/index-tts/index-tts>
- IndexTTS License：<https://github.com/index-tts/index-tts/blob/main/LICENSE>
- PostgreSQL：<https://www.postgresql.org/>
- pgvector：<https://github.com/pgvector/pgvector>
- OpenTelemetry：<https://opentelemetry.io/>
