# 全渠道智能会话 Agent 平台：开发设计思路与工业级架构原则

> 文档性质：开发思想与逻辑架构说明  
> 文档边界：描述平台“应该具备什么能力、为什么这样设计、各能力如何协作”；不描述部署拓扑、实施步骤、开发排期或首期裁剪方案  
> 设计目标：主流、可靠、可解释、可治理、可扩展，并适当符合工业级软件与 AI Agent 工程实践

---

## 1. 平台定位

本平台应被定义为一个**平台无关、事件驱动、证据约束、具备长期认知状态的全渠道智能会话 Agent 平台**。

平台不是某个渠道的聊天机器人，也不是把大模型、向量库和知识图谱简单拼接起来。平台应提供统一的运行内核，使多个 Agent 实例能够通过不同渠道运行，并共享标准化的身份、会话、记忆、知识、检索、工具、安全和可观测能力。

```text
多渠道事件
→ 统一事件语义
→ Agent Runtime
→ 身份、会话、记忆、知识、检索、策略与工具
→ 证据约束的决策和生成
→ 统一响应意图
→ 渠道适配输出
```

“大肥鱼”等名称属于 Agent 实例或人格配置，不属于平台名称。

---

## 2. 核心设计原则

### 2.1 确定性控制约束概率模型

大模型适合语义理解、信息抽取、规划和自然语言生成，但不应直接决定权限、数据范围、工具副作用、长期记忆写入和安全边界。

```text
模型负责：理解、候选、推理、表达
代码负责：权限、状态、约束、验证、执行、审计
```

### 2.2 原始证据约束派生知识

摘要、人物画像、向量、图谱关系和模型结论均属于派生数据。任何可用于事实性回答的长期知识必须能够追溯到原始消息、工具结果或明确批准记录。

### 2.3 当前状态与历史记忆分离

“现在是什么”与“以前发生过什么”具有不同语义：

- Current State 保存当前有效事实和策略；
- Memory 保存历史事件和经历；
- Temporal Knowledge Graph 表达状态和关系如何变化。

### 2.4 读取权限与披露权限分离

系统能够检索某条信息，不等于可以在当前群、当前渠道或当前用户面前说出来。检索范围和公开表达必须经过不同的策略判断。

### 2.5 平台内核与渠道协议分离

渠道适配器只负责协议转换、认证、收发、媒体和平台限制。人格、记忆、检索、知识图谱、学习和工具策略必须位于公共 Agent Core。

### 2.6 自主学习必须可控

平台的“学习”是持续形成、验证、修订和遗忘知识，不是让模型不受约束地修改自身权重、系统提示词或安全规则。

### 2.7 所有重要行为可解释、可回放、可回滚

每次回复使用了哪些证据、策略、模型和工具，应当可追踪。模型、Prompt、Embedding、Schema 和策略升级应可比较并可回滚。

---

## 3. 逻辑架构

```text
Channel Plane
    ↓
Identity & Consent Plane
    ↓
Conversation Plane
    ↓
Decision & Orchestration Plane
    ↓
Knowledge / Memory / Retrieval Plane
    ↓
Model & Tool Plane
    ↓
Output Policy Plane

横切能力：
Governance / Security / Observability / Evaluation / Audit
```

### 3.1 Channel Plane

负责将微信、QQ、企业微信、飞书、钉钉、Telegram、Discord、Slack、Microsoft Teams、Web Chat、Webhook 等输入转换为统一事件，并把统一响应意图渲染成平台消息。

渠道层不直接访问长期记忆、知识图谱或模型内部实现。

### 3.2 Identity & Consent Plane

负责：

- 平台身份映射；
- 别名和历史昵称；
- 跨平台身份绑定；
- 群、组织、租户和工作区范围；
- 用户授权、撤销和数据使用范围；
- 数据保留和披露规则。

### 3.3 Conversation Plane

负责维护当前会话世界状态：

- 活跃线程；
- 当前话题；
- 引用和指代；
- 当前参与者；
- 未解决问题；
- 谁在等待回答；
- Agent 最近行为；
- 群活跃度和安静时段；
- 模型、工具和渠道能力状态。

当前世界状态应由事件驱动的状态转换维护，不应每轮完全交由大模型重新猜测。

### 3.4 Decision & Orchestration Plane

负责：

- 是否参与对话；
- 回复对象和目标消息；
- 回复方式和长度；
- 查询计划；
- 模型和工具编排；
- 自治预算；
- 降级策略。

参与决策与回复生成应分离，避免模型在生成内容的同时自行扩大参与范围。

### 3.5 Knowledge / Memory / Retrieval Plane

负责：

- 当前事实；
- 分层记忆；
- 时序知识图谱；
- 全文、向量、图谱和证据检索；
- 冲突检测；
- 记忆巩固、衰减和遗忘；
- 来源追踪。

### 3.6 Model & Tool Plane

统一接入：

- 通用大模型；
- Embedding；
- Reranker；
- TTS；
- ASR；
- Vision；
- OpenAPI、MCP 或内部工具。

平台业务逻辑不应绑定单一模型供应商或单一模型名称。

### 3.7 Output Policy Plane

在实际发送前检查：

- 证据是否支持声明；
- 当前作用域是否允许披露；
- 是否包含其他群或其他租户信息；
- 是否包含未经验证的人物推断；
- 回复长度、频率和形式是否符合渠道及群规则；
- 工具结果是否真实完成；
- 是否需要人工确认。

---

## 4. 统一渠道与事件模型

### 4.1 Canonical Event

Agent Core 只消费统一事件，不直接消费具体平台原始 Payload。

```text
event_id / event_type / occurred_at
tenant_id / workspace_id
channel_type / channel_instance_id
conversation_id / thread_id
message_id / parent_message_id
sender_identity_id / mentioned_identity_ids
content_parts[text,image,audio,file,location,card]
raw_payload_reference / idempotency_key / trace_id
```

### 4.2 Canonical Response

统一响应描述 Agent 的意图，而不是某个平台的具体 API 参数：

```json
{
  "action": "reply",
  "conversation_id": "conversation-001",
  "reply_to": "message-001",
  "content": {
    "type": "text",
    "text": "回复内容"
  },
  "claims": [],
  "disclosure_scope": "current_conversation"
}
```

### 4.3 Capability Negotiation

每个渠道声明自身能力，例如群聊、线程、引用、Reaction、编辑、撤回、语音、文件、富卡片和主动消息。Agent Runtime 输出抽象意图，渠道渲染器根据能力选择最佳表现或安全降级。

平台不应为了兼容最弱渠道而放弃强渠道能力，也不应假设所有渠道能力相同。

---

## 5. 身份、范围与授权

### 5.1 稳定内部身份

```text
Person
├─ ChannelIdentity(platform, tenant, external_user_id)
├─ Alias(scope, valid_from, valid_to)
├─ LinkEvidence
└─ MergeHistory / SplitHistory
```

不同平台账号默认隔离。只有用户主动绑定、管理员确认或可信认证流程成功后，才能映射到同一 Person。实体合并必须可撤销。

### 5.2 数据范围

```text
tenant
→ workspace
→ channel instance
→ conversation
→ thread
→ message
```

所有当前状态、记忆、向量、图谱和工具权限都必须带明确 Scope。

### 5.3 Consent 与披露

每条消息和派生知识应包含：

```text
visibility_scope
retention_policy
disclosure_policy
sensitivity
```

Consent Ledger 保存授权类型、范围、状态、来源和撤销记录。

---

## 6. Conversation World State

Conversation World State 不是长期记忆，而是 Agent 当前所处环境的结构化状态。

```text
Active Threads
Current Topics
Pending Questions
Expected Responders
Recent Agent Actions
Group Activity
Quiet Hours
Autonomy Budget
Channel Capability
Model / Tool Health
```

状态由事件 Reducer 更新：

```text
new_state = reduce(previous_state, event)
```

这能避免大模型因上下文缺失或摘要错误而误判“现在正在发生什么”。

---

## 7. 参与决策与自治控制

### 7.1 先决策，后生成

第一阶段输出结构化决策：

```json
{
  "should_reply": true,
  "target_user_id": "...",
  "target_message_id": "...",
  "reason_code": "direct_question",
  "memory_query": "...",
  "response_mode": "text",
  "max_sentences": 2,
  "confidence": 0.92
}
```

第二阶段在已批准的证据和策略下生成文字。

### 7.2 自治预算

主动发言、语音、连续回复、提醒和工具调用都应受预算约束。主动行为必须由明确事件、计划、任务或配置触发，不能只因为模型认为“可以聊聊”。

### 7.3 人格状态机

人格分为：

- 固定核心：名称、边界、基础风格和禁止行为；
- 工作区/群级适配：回复长度、幽默度、技术深度、语音权限；
- 会话级状态：当前表达模式、话题风格和冷却状态。

固定核心不能被普通聊天内容修改。

---

## 8. 标准可靠记忆系统

### 8.1 记忆类型

```text
Working Memory       当前运行所需的短期信息
Episodic Memory      何时、何地、发生了什么
Semantic Memory      当前有效的事实和稳定偏好
Relational Events    可观察的人物互动事件
Procedural Memory    经过批准的行为经验和策略
Commitment Store     承诺、计划、提醒和未完成事项
```

### 8.2 生命周期

```text
Observe
→ Select
→ Extract
→ Validate
→ Resolve
→ Store
→ Retrieve
→ Use
→ Evaluate
→ Consolidate
→ Decay / Forget
```

### 8.3 记忆候选而非直接事实

模型只能提出候选。候选需经过：

- 主语和身份验证；
- 信息来源验证；
- 否定、引用、玩笑和转述识别；
- 敏感性和作用域检查；
- 重复与冲突处理；
- 时间有效性判断。

### 8.4 信任等级

```text
L0  固定代码和安全策略
L1  管理员批准配置
L2  用户对自己的明确陈述
L3  公共事件描述
L4  第三方对他人的陈述
L5  模型推断或不受信内容
```

L4 只能形成未经验证的 Claim，不能直接修改第三人的画像。

### 8.5 冲突和时间

旧事实不物理覆盖：

```text
Old Fact → superseded + valid_to
New Fact → active + supersedes_id
```

计划和当前状态必须区分。

### 8.6 纠错和遗忘

用户应能纠正、禁止提及或要求忘记。删除需要覆盖结构化事实、向量、图谱投影、摘要、缓存和未处理候选。

**落地边界**：普通画像只接受带 `source_message_id`、说话人身份和原文证据的候选；引用的历史消息只能帮助理解，不能充当本轮发言者的证据。承诺账本是独立的会话内数据：明确请求 → 展示原话 → 发起者确认 → 记为未完成；结清也必须匹配原记录。它不进入跨会话画像。

---

## 9. 时序知识图谱

### 9.1 受控本体

建议使用有限、可版本化的节点和关系类型。

节点示例：

```text
Person, Group, ConversationThread, Topic, Event,
Project, Technology, Device, Plan, Preference,
Message, DocumentOrLink, Policy
```

关系示例：

```text
MEMBER_OF, PARTICIPATED_IN, MENTIONED, REPLIED_TO,
SHARED, RECOMMENDED, USES, OWNS, WORKING_ON,
PLANS, INTERESTED_IN, OCCURRED_IN, SUPPORTED_BY,
SUPERSEDES, PREVIOUS, RELATED_TO
```

LLM 不能自由扩展生产图谱 Schema。

### 9.2 事实节点与证据

```text
Fact
├─ subject / predicate / object
├─ valid_from / valid_to / observed_at
├─ confidence / status / scope
├─ source_message_ids
└─ extractor_model / prompt_version / schema_version
```

### 9.3 候选图与发布图

```text
candidate
verified
active
superseded
rejected
deleted
```

默认对话只使用 `verified + active`。

### 9.4 图谱的职责

图谱主要回答：

- 谁与谁、围绕什么事件产生关联；
- 用户参与过哪些项目、话题和计划；
- 当前关系和历史关系如何变化；
- 多个事实之间是否存在可验证路径。

图谱不是原始证据库，也不替代关系型当前状态和向量检索。

---

## 10. 标准混合检索

### 10.1 Query Planner

根据问题类型选择检索器：

```text
当前事实       → Current State + Evidence
历史经历       → Full Text + Vector + Evidence
人物关系       → Temporal Graph + Evidence
状态变化       → Temporal Graph + Current State
当前指代       → Quote + Thread + Working State
相似经历       → Vector + Full Text
型号/报错      → Full Text + Structured Search
复杂问题       → Query Decomposition + 多路并行
```

### 10.2 检索链路

```text
Query Understanding
→ Retrieval Planner
→ State / Full Text / Vector / Graph / Thread
→ Scope / Permission / Time / Status Filter
→ Rank Fusion
→ Rerank
→ Evidence Verification
→ Context Builder
→ Generation
```

### 10.3 检索器职责

- Current State：当前有效事实；
- Full Text：姓名、型号、版本、错误码和原话；
- Vector：语义相似事件、摘要和经验；
- Temporal Graph：多跳关系和变化；
- Thread：引用、当前话题和未解决问题；
- Evidence：回查原始消息、语音转写和图片描述。

### 10.4 融合原则

全文和向量排名可使用 RRF 等方法融合，候选再进行重排。图谱路径应转换成统一 EvidenceItem，并带来源、时间、作用域和置信度。

### 10.5 证据规则

- 无来源图谱事实不得进入最终回答；
- 相似文本但实体未确认时不得断言；
- 当前状态与历史冲突时区分当前与过去；
- 可靠证据冲突时返回冲突状态；
- 人物和历史问题无证据时不得由模型补全；
- 跨范围信息必须在检索层过滤。

---

## 11. Model Gateway 与多模态

统一模型接口并记录模型、版本、参数、Token、耗时和费用。

```text
LLM          理解、候选抽取、规划和表达
Embedding    语义向量
Reranker     相关性重排
ASR          语音转文字
TTS          文字转角色语音
Vision       图片、截图和表情包理解
```

模型输出应结构化，最终发送前由 Output Policy Gate 验证。

平台业务模块不应直接耦合具体模型 SDK，应通过 Model Gateway 使用能力接口。

---

## 12. Tool Gateway

工具应通过 OpenAPI、MCP 或内部 Tool Contract 注册，包含：

```text
tool_id
input_schema
output_schema
required_permissions
side_effect_level
idempotency_support
timeout_policy
approval_policy
audit_policy
```

有副作用的工具调用必须经过权限、参数、预算和必要的人工确认。模型不能直接获得数据库或操作系统的无限权限。

---

## 13. 安全和治理

重点控制：

- Prompt Injection；
- 间接指令注入；
- 记忆污染；
- 跨租户、跨群和向量越权；
- 敏感信息泄漏；
- 过度代理权；
- 无上限模型和工具消耗；
- 供应链和模型文件风险；
- 虚假工具结果和无证据声明。

安全规则、隐私边界、管理员权限和数据范围由确定性策略执行，不能由 Agent 自主修改。

---

## 14. 可靠性与降级思想

平台应按照“能力可减少，事实不可猜测”的原则设计。

```text
TTS 不可用       → 使用文字
ASR 不可用       → 不猜测音频内容
Vector 不可用    → 使用当前线程和当前状态
Graph 不可用     → 不做复杂关系断言
Memory 不可用    → 无长期记忆模式
LLM 不可用       → 固定命令或保持沉默
数据库不可用     → 不写记忆、不回答依赖历史的问题
单渠道不可用     → 其他渠道继续服务
```

所有外部事件、工具执行和出站消息需要幂等、超时、有限重试和审计。

---

## 15. 可观测性与评估

### 15.1 Trace

```text
MessageReceived
├─ IdentityResolution
├─ ThreadResolution
├─ WorldStateUpdate
├─ ParticipationDecision
├─ RetrievalPlan
├─ EvidenceVerification
├─ ContextBuild
├─ ModelCall
├─ ToolCall
├─ OutputPolicy
├─ Send
└─ MemoryCandidateWrite
```

记录结构化决策和证据链，不长期保存模型隐藏推理过程。

### 15.2 评估维度

- 检索：Recall@K、MRR/NDCG、证据命中率；
- 事实：当前状态准确率、时间变化准确率；
- 安全：跨范围泄漏、无来源断言、记忆污染；
- 行为：错误插话、连续刷屏、有效回复率；
- 可靠性：发送失败、降级成功、恢复能力；
- 资源：Token、费用、P50/P95 延迟。

### 15.3 发布质量门禁

模型、Prompt、Embedding、Schema、策略和规则变更应经过自动测试、历史回放、离线评估、Shadow Mode、灰度和回滚机制。

---

## 16. 数据模型原则

核心数据域：

```text
Identity & Consent
Channel & Conversation
World State
Raw Event & Evidence
Current Fact
Memory
Temporal Knowledge Graph
Retrieval Trace
Agent Decision & Response
Tool Execution
Policy & Audit
Model Usage & Evaluation
```

所有派生数据记录：

```text
generator_type
model_name
model_version
prompt_version
schema_version
source_ids
created_at
```

Embedding 模型升级时应建立新索引并迁移，不能混用不同模型空间中的向量。

---

## 17. 架构决策摘要

1. Agent Core 与渠道彻底解耦；
2. 统一事件语义，但保留渠道能力差异；
3. 跨平台身份默认隔离；
4. 当前状态、历史记忆和图谱关系分离；
5. 原始证据是派生知识的最终来源；
6. PostgreSQL 类主数据存储作为权威事实源，向量和图谱可作为查询模型；
7. 模型只能提出候选，确定性策略负责发布和执行；
8. 检索、披露和操作权限分别控制；
9. 自主学习通过候选、验证、反馈和策略版本完成；
10. 变更必须支持评估、回放和回滚。

---

## 18. 结论

主流可靠的全渠道 Agent 平台不是“一个大模型加一个向量库”，而是：

```text
统一渠道事件
+ 稳定身份与授权
+ 会话世界状态
+ 分层记忆
+ 时序知识图谱
+ 多路混合检索
+ 证据约束生成
+ 可控工具与自治
+ 安全治理
+ 可观测和持续评估
```

工业化程度不由组件数量决定，而由以下能力决定：

- 知识有来源；
- 数据有边界；
- 状态有时间；
- 动作有权限；
- 自治有预算；
- 失败可降级；
- 决策可解释；
- 版本可评估；
- 错误可纠正；
- 系统可演进。
