# 工程架构与模块边界

渠道适配器把原始消息转换为 CanonicalEvent。平台在应用层编排接收、决策与回复，事务内写业务记录和 Outbox。通道消费 CanonicalResponse，送达结果回采后才推进依赖真实交互的关系状态。

| 边界 | 开发时遵守的约束 | 核对入口 |
|---|---|---|
| conversation | 管理会话水位、参与、回复与出站审计，领域规则用显式输入重放 | [模块](../../src/nexus/modules/conversation) |
| identity、access | 身份解析与角色、会话准入分别裁决；显示名只参与查找 | [身份](../../src/nexus/modules/identity) · [准入](../../src/nexus/modules/access) |
| knowledge | 事实、候选、来源及遗忘的状态变化在事务内提交 | [模块](../../src/nexus/modules/knowledge) |
| 装配与测试 | 组合根注入端口实现；领域单测覆盖不变量，隔离数据库覆盖回滚／并发，契约测试覆盖通道边界 | [装配](../../src/nexus/bootstrap) · [依赖规则](../../.importlinter) |

下文保留平台设计约束。能力落地程度见 [交付台账](../全渠道智能会话Agent平台_开发进度追踪.md)，组件选型见 [技术决策](全渠道智能会话Agent平台_技术栈决策记录.md)。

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


## 设计来源与验证

[开发设计思路与工业级架构原则](../90-归档/开发设计思路与工业级架构原则（原稿）.md) · [工程架构与分步实施方案](../40-验证记录/工程架构与分步实施方案（记录）.md)。
