# 全渠道智能会话 Agent 平台：数据库设计 v1

> 文档性质：表结构设计（v1 初版，随领域模型演进）  
> 适用范围：PostgreSQL 17 + pgvector  
> 上游依据：《开发设计思路》数据模型章节、《技术栈决策记录》DR-005  
> 当前已建：`inbound_events` / `conversations` / `messages` / `outbox`（migration 0001）

---

## 1. 设计原则

### 1.1 三条例行规则

```text
P1  事实只有一处权威来源：PostgreSQL。Redis 只做事件流与短期状态，不做长期事实
P2  外部组件（RAGFlow / Cognee）的内部数据不是平台事实，只存 external_resource_mapping
P3  JSONB 只承载"结构不稳定或仅整体读写"的数据，不承载需要按字段查询/约束的业务属性
```

### 1.2 P3 的判据（最容易做错的一条）

| 场景 | 选择 |
|---|---|
| 需要 `WHERE` / `JOIN` / 唯一约束 / 外键 | **必须有独立列** |
| 需要原子更新其中某个字段 | **必须有独立列**（JSONB 更新会导致整行重写） |
| 只整体读写、结构可能变化、无需索引（如 `content_parts`、`state`） | JSONB |

**反例**：把 `sensitivity` 放进 JSONB —— 之后所有披露策略查询都要全表扫。

### 1.3 统一约定

```text
主键      业务标识用 TEXT（渠道 ID 直接可读，排障成本最低）；仅 outbox / audit 用 BIGSERIAL
时间      TIMESTAMPTZ，一律 UTC 存储，时区转换在应用层
租户      tenant_id 必填；workspace_id 可空。v1 不用它做隔离，但所有表都留
乐观锁    version INTEGER NOT NULL DEFAULT 0（仅聚合根表）
软删除    仅 identity / conversation 支持；事实与记忆必须物理删除（见 4.2）
命名      表名复数下划线；外键 <table>_id；唯一约束 uq_<table>_<语义>；索引 ix_<table>_<列>
```

### 1.4 明确不做的

| 不做 | 理由 |
|---|---|
| 分区表 | 单机规模远未到；过早分区反而拖慢写入 |
| 逻辑删除全局开关 | 遗忘请求要求物理删除，混用会导致"删了但还能召回" |
| 数据库级多租户（RLS） | v1 单租户；RLS 会在 P7 多租户时统一加，避免现在写错策略 |
| 触发器维护 `updated_at` | 应用层显式赋值，避免"谁改的"不可追溯 |
| 数据库生成 UUID | 主键用业务 ID，无业务含义的表才用序列 |

---

## 2. 表清单与归属

### 2.1 全景（按模块）

```text
conversation（会话）
├─ inbound_events         ✅ 已建
├─ conversations          ✅ 已建
├─ messages               ✅ 已建
├─ autonomy_budgets       ⬜ 0002
└─ chat_actions           ⬜ 0002   决策与行为的审计流

knowledge（知识）
├─ fact_records           ⬜ 0003
├─ memory_candidates      ⬜ 0003
├─ forget_requests        ⬜ 0003
└─ embeddings             ⬜ 0003

identity（身份）
├─ persons                ⬜ 0004
├─ channel_identities     ⬜ 0004
└─ identity_aliases       ⬜ 0004

governance（治理）
├─ consent_ledger         ⬜ 0004
└─ audit_log              ⬜ 0004

platform（平台）
├─ channel_instances      ⬜ 0004
├─ external_resource_mapping ⬜ 0005
└─ cost_ledger            ⬜ 0005

shared（跨模块）
└─ outbox                 ✅ 已建
```

### 2.2 实施分批

| 迁移 | 内容 | 解封的欠账 |
|---|---|---|
| `0001_init` | 4 张管道表 | — ✅ |
| `0002_conversation` | `autonomy_budgets` / `chat_actions` | P4-R1、P4-R2 |
| `0003_knowledge` | `fact_records` / `memory_candidates` / `forget_requests` / `embeddings` | P5-R1、P5-R4 |
| `0004_reason_code_and_indexes` | `chat_actions.model_reason` + 两个扫描索引 | P4-R13 ✅ |
| `0004_identity_governance` | `persons` / `channel_identities` / `identity_aliases` / `consent_ledger` / `audit_log` / `channel_instances` | P4-R4、P7-R5 |
| `0005_platform` | `external_resource_mapping` / `cost_ledger` | P4-R8、P6-R3 |

**先做 0002 与 0003** —— 它们对应已写完的领域代码，边写边验证。

---

## 3. 逐表设计

### 3.1 `autonomy_budgets`（0002）

自治预算。**必须持久化**，否则重启后能量重置，频控失效。

```sql
CREATE TABLE autonomy_budgets (
    conversation_id     TEXT PRIMARY KEY
                        REFERENCES conversations(conversation_id) ON DELETE CASCADE,
    tenant_id           TEXT        NOT NULL,
    energy              INTEGER     NOT NULL,
    last_refill_at      TIMESTAMPTZ NOT NULL,
    max_energy          INTEGER     NOT NULL,
    regen_per_minute    INTEGER     NOT NULL,
    busy_threshold      INTEGER     NOT NULL,
    version             INTEGER     NOT NULL DEFAULT 0,
    CONSTRAINT ck_autonomy_energy_range CHECK (energy >= 0 AND energy <= max_energy),
    CONSTRAINT ck_autonomy_regen_nonneg CHECK (regen_per_minute >= 0)
);
```

**为什么规则一起存**：`AutonomyRules` 是可配置的，历史数据必须能回答"当时用的是哪套参数"。

### 3.2 `chat_actions`（0002）

Agent 行为审计流。对应 `AgentAction`，同时是频控与冷却的数据源。

```sql
CREATE TABLE chat_actions (
    action_id           BIGSERIAL PRIMARY KEY,
    tenant_id           TEXT        NOT NULL,
    conversation_id     TEXT        NOT NULL,
    kind                TEXT        NOT NULL,   -- reply / react / no_reply / proactive
    target_message_id   TEXT,
    reason_code         TEXT,                   -- 机器码，闭集，可 GROUP BY
    model_reason        TEXT,                   -- 模型自己给的理由原话（自由文本）
    cost_micro_usd      BIGINT      NOT NULL DEFAULT 0,
    occurred_at         TIMESTAMPTZ NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_chat_actions_conversation_time ON chat_actions (conversation_id, occurred_at DESC);
-- 自动回复桥接用 NOT EXISTS 反连接这两列来判断"这条消息决策过没有"。
-- 没有它，每轮扫描都要全表扫 chat_actions。
CREATE INDEX ix_chat_actions_target ON chat_actions (conversation_id, target_message_id)
    WHERE target_message_id IS NOT NULL;
```

**为什么 `reason_code` 与 `model_reason` 分开**：审计码要能 `GROUP BY`（所以必须是闭集机器码），
模型给的理由要能读（所以是自由文本）。两者塞进一个字段会让前者被污染——实测曾写成
`model_suppressed:纯寒暄，无工作技术内容，不值得回复`，既无法聚合也无法约束长度。

**`cost_micro_usd` 是汇总值不是单次调用**：`audit.model_calls[].cost_micro_usd` 记每次调用，
这张表记一次决策的总和，便于直接 `SELECT sum(cost_micro_usd)` 回答"这个月花了多少"。

**不加外键到 messages**：`target_message_id` 可能指向未入库的历史消息（微信通道首次启动只回看 120 秒）。

### 3.3 `fact_records`（0003）

事实版本链。对应 `FactRecord`。

```sql
CREATE TABLE fact_records (
    fact_id             TEXT PRIMARY KEY,
    tenant_id           TEXT        NOT NULL,
    workspace_id        TEXT,
    subject_identity_id TEXT        NOT NULL,
    predicate           TEXT        NOT NULL,
    value               TEXT        NOT NULL,
    status              TEXT        NOT NULL,   -- active / superseded / retracted
    confidence          REAL        NOT NULL DEFAULT 1.0,
    sensitivity         TEXT        NOT NULL DEFAULT 'internal',
    valid_from          TIMESTAMPTZ NOT NULL,
    valid_to            TIMESTAMPTZ,
    supersedes_id       TEXT        REFERENCES fact_records(fact_id),
    superseded_by_id    TEXT        REFERENCES fact_records(fact_id),
    source_candidate_id TEXT        NOT NULL,
    recorded_at         TIMESTAMPTZ NOT NULL DEFAULT now(),

    CONSTRAINT ck_fact_confidence CHECK (confidence >= 0 AND confidence <= 1),
    CONSTRAINT ck_fact_valid_range CHECK (valid_to IS NULL OR valid_to > valid_from),
    CONSTRAINT ck_fact_active_no_valid_to CHECK (status <> 'active' OR valid_to IS NULL),
    CONSTRAINT ck_fact_superseded_complete CHECK (
        status <> 'superseded' OR (valid_to IS NOT NULL AND superseded_by_id IS NOT NULL)
    )
);
```

**核心约束：同一 `(subject, predicate)` 至多一条 `active`**

```sql
CREATE UNIQUE INDEX uq_fact_records_active
    ON fact_records (tenant_id, subject_identity_id, predicate)
    WHERE status = 'active';
```

> 这是**部分唯一索引**。它由数据库强制"当前事实唯一"，而应用层的 `FactLedger.__post_init__` 只是提前告知。
> 两者都要有：应用层给好错误信息，数据库给最终保证。

### 3.4 `memory_candidates`（0003）

记忆候选。对应 `MemoryCandidate`，含验证结果。

```sql
CREATE TABLE memory_candidates (
    candidate_id        TEXT PRIMARY KEY,
    tenant_id           TEXT        NOT NULL,
    workspace_id        TEXT,
    subject_identity_id TEXT        NOT NULL,
    predicate           TEXT        NOT NULL,
    value               TEXT        NOT NULL,
    source_kind         TEXT        NOT NULL,
    trust_level         SMALLINT    NOT NULL,   -- 0..5，与 TrustLevel 对应
    stated_by_identity_id TEXT,
    source_ref          TEXT,
    text_snippet        TEXT,
    sensitivity         TEXT        NOT NULL DEFAULT 'internal',
    occurred_at         TIMESTAMPTZ NOT NULL,

    validation_status   TEXT        NOT NULL DEFAULT 'pending',
    validation_reasons  TEXT[]      NOT NULL DEFAULT '{}',
    validated_at        TIMESTAMPTZ,
    resulting_fact_id   TEXT        REFERENCES fact_records(fact_id),

    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_candidate_trust CHECK (trust_level BETWEEN 0 AND 5)
);
CREATE INDEX ix_memory_candidates_pending
    ON memory_candidates (tenant_id, validation_status)
    WHERE validation_status IN ('pending', 'needs_review');
```

**为什么 `validation_reasons` 用 `TEXT[]` 而不是 JSONB**：它是有限的枚举值列表，数组可以直接 `WHERE 'negation_detected' = ANY(validation_reasons)` 查询，JSONB 做不到。

### 3.5 `forget_requests`（0003）

遗忘请求与其执行状态。

```sql
CREATE TABLE forget_requests (
    request_id          BIGSERIAL PRIMARY KEY,
    tenant_id           TEXT        NOT NULL,
    subject_identity_id TEXT        NOT NULL,
    predicates          TEXT[]      NOT NULL DEFAULT '{}',
    targets             TEXT[]      NOT NULL,
    reason              TEXT        NOT NULL DEFAULT '',
    requested_by        TEXT        NOT NULL DEFAULT '',
    status              TEXT        NOT NULL DEFAULT 'pending',  -- pending/running/done/failed
    completed_targets   TEXT[]      NOT NULL DEFAULT '{}',
    requested_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at        TIMESTAMPTZ
);
```

> **这张表本身不可删**。用户要求遗忘的是他的数据，不是"我们收到了遗忘请求"这件事。
> 没有这张表，未来无法证明"我们确实执行了"。

### 3.6 `embeddings`（0003）

向量索引。**模型版本是一等公民**。

```sql
CREATE TABLE embeddings (
    embedding_id        BIGSERIAL PRIMARY KEY,
    tenant_id           TEXT        NOT NULL,
    object_type         TEXT        NOT NULL,   -- message / fact / document_chunk / summary
    object_id           TEXT        NOT NULL,
    model_id            TEXT        NOT NULL,
    model_revision      TEXT        NOT NULL,
    dimension           SMALLINT    NOT NULL,
    embedding           vector(1024),           -- bge-m3 默认 1024
    content_hash        TEXT        NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),

    CONSTRAINT uq_embeddings_object UNIQUE (tenant_id, object_type, object_id, model_id, model_revision)
);
CREATE INDEX ix_embeddings_hnsw ON embeddings
    USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64);
```

**为什么 `model_revision` 必须参与唯一约束**：模型升级后新旧向量共存，才能做双索引迁移与效果对比（DR-004 硬约束第 7 条）。

**为什么用 `vector(1024)` 固定维度**：pgvector 的 HNSW 索引要求固定维度。若要换模型且维度不同 → 必须新建列或新建表，这正好逼你走迁移流程。

### 3.7 `persons` / `channel_identities` / `identity_aliases`（0004）

```sql
CREATE TABLE persons (
    person_id           TEXT PRIMARY KEY,
    tenant_id           TEXT        NOT NULL,
    display_name        TEXT,
    merged_into         TEXT        REFERENCES persons(person_id),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    version             INTEGER     NOT NULL DEFAULT 0
);

CREATE TABLE channel_identities (
    identity_id         TEXT PRIMARY KEY,
    tenant_id           TEXT        NOT NULL,
    person_id           TEXT        REFERENCES persons(person_id),
    channel_type        TEXT        NOT NULL,
    channel_instance_id TEXT        NOT NULL,
    channel_user_id     TEXT        NOT NULL,
    display_name        TEXT,
    first_seen_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at        TIMESTAMPTZ,
    CONSTRAINT uq_channel_identities UNIQUE (tenant_id, channel_instance_id, channel_user_id)
);

CREATE TABLE identity_aliases (
    alias_id            BIGSERIAL PRIMARY KEY,
    identity_id         TEXT        NOT NULL REFERENCES channel_identities(identity_id),
    alias               TEXT        NOT NULL,
    valid_from          TIMESTAMPTZ NOT NULL,
    valid_to            TIMESTAMPTZ
);
CREATE INDEX ix_identity_aliases_lookup ON identity_aliases (identity_id, valid_from DESC);
```

**身份合并用 `merged_into` 而不是删除**：合并必须可撤销（文档 5.1），物理删除就失去了撤销依据。

### 3.8 `consent_ledger` / `audit_log`（0004）

```sql
CREATE TABLE consent_ledger (
    consent_id          BIGSERIAL PRIMARY KEY,
    tenant_id           TEXT        NOT NULL,
    person_id           TEXT        NOT NULL,
    scope               TEXT        NOT NULL,
    consent_type        TEXT        NOT NULL,
    status              TEXT        NOT NULL,   -- granted / revoked
    source              TEXT        NOT NULL,
    granted_at          TIMESTAMPTZ,
    revoked_at          TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE audit_log (
    audit_id            BIGSERIAL PRIMARY KEY,
    tenant_id           TEXT        NOT NULL,
    actor_type          TEXT        NOT NULL,   -- user / admin / system / agent
    actor_id            TEXT,
    action              TEXT        NOT NULL,
    target_type         TEXT,
    target_id           TEXT,
    outcome             TEXT        NOT NULL,   -- allowed / blocked / degraded
    reason_code         TEXT,
    trace_id            TEXT,
    detail              JSONB       NOT NULL DEFAULT '{}'::jsonb,
    occurred_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_audit_log_time ON audit_log (tenant_id, occurred_at DESC);
```

**审计表只追加，不更新不删除**。可以用 `REVOKE UPDATE, DELETE` 在数据库层强制。

### 3.9 `channel_instances`（0004）

渠道实例注册与能力声明。

```sql
CREATE TABLE channel_instances (
    channel_instance_id TEXT PRIMARY KEY,
    tenant_id           TEXT        NOT NULL,
    channel_type        TEXT        NOT NULL,
    adapter_version     TEXT,
    status              TEXT        NOT NULL DEFAULT 'offline',  -- online/offline/degraded
    capabilities        JSONB       NOT NULL DEFAULT '{}'::jsonb,
    last_heartbeat_at   TIMESTAMPTZ,
    registered_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

**`capabilities` 用 JSONB 是对的**：能力声明整体读写，不按字段查询，且随渠道演进会加字段。

---

## 4. 跨表约定

### 4.1 时间语义

```text
occurred_at   业务发生时间（渠道时间戳，可能乱序）
recorded_at   平台落库时间（单调，用于审计）
valid_from    事实生效时间（可用于回填历史）
```

三者**不能混用**。查询"当时知道什么"用 `recorded_at`，查询"事实何时为真"用 `valid_from`。

### 4.2 删除语义

| 表 | 删除方式 | 理由 |
|---|---|---|
| `fact_records` | **物理删除**（遗忘请求） | 残留即可被检索到，等于没删 |
| `memory_candidates` | **物理删除** | 同上 |
| `embeddings` | **物理删除** | 同上 |
| `conversations` | 软删除（`deleted_at`） | 需要保留消息链完整性 |
| `audit_log` | **永不删除** | 遗忘本身必须留痕 |
| `forget_requests` | **永不删除** | 证明已执行的唯一凭证 |
| `outbox` | 投递后归档（`published_at` + 定期清理） | 纯管道数据 |

> **这一条是 P5 遗忘功能能否成立的关键**。混用软删除会让"用户要求忘掉"变成"标记了一下"。

### 4.3 索引原则

只建三类索引：

```text
1  唯一约束（业务规则，必须有）
2  主查询路径（按 conversation_id / tenant_id + 时间）
3  部分索引（WHERE status = 'pending' 之类的高选择性条件）
```

不建"可能有用"的索引。每个索引都要能在代码里指出对应的查询。

---

## 5. 与领域模型的映射

| 领域对象 | 表 | 映射方式 |
|---|---|---|
| `Conversation` | `conversations` | 逐列映射（务实分层：它是聚合根但字段稳定） |
| `ConversationState` | `conversations.state` | JSONB（整体读写，无字段查询） |
| `IncomingMessage` | `messages` | 逐列映射 |
| `AutonomyBudget` | `autonomy_budgets` | 逐列映射（需原子更新 energy） |
| `FactRecord` | `fact_records` | 逐列映射 + 部分唯一索引 |
| `MemoryCandidate` | `memory_candidates` | 逐列 + `validation_reasons` 用数组 |
| `Claim` | `chat_actions.detail` 内 | 不独立建表（每条消息几条 claim，无需单独查询） |
| `ChannelCapabilities` | `channel_instances.capabilities` | JSONB |

---

## 6. 验证策略

每批迁移必须配三类测试：

```text
1  迁移测试      upgrade → 表存在 → downgrade → 表消失 → 再 upgrade
2  约束测试      每个 CHECK / UNIQUE 都要有一条"故意违反"的测试
3  幂等测试      同一 INSERT 两次（有 ON CONFLICT 语义的表）
```

**约束测试举例**（必须有，否则约束形同虚设）：

```text
[ ] 插入两条 active 的 (subject, predicate) → 唯一索引报错
[ ] energy > max_energy → CHECK 报错
[ ] status='superseded' 但 valid_to 为空 → CHECK 报错
[ ] 同一 (tenant, instance, user) 重复插入 channel_identities → 唯一约束报错
[ ] recall 正常，但物理删除后向量检索不再命中
```

---

## 7. 待确认事项

| # | 事项 | 影响 |
|---|---|---|
| 1 | `embeddings` 是否现在就建（P5 才用） | 建了不用是浪费，不建则 P5 要加迁移 |
| 2 | `identity` 三张表现在是否建（P4-R4 需要 `identity_id` 外键） | 不建则 `fact_records.subject_identity_id` 无外键 |
| 3 | `vector(1024)` 是否固定为 bge-m3 维度 | 换模型需新列/新表 |
| 4 | 是否保留 `audit_log` 的数据库级防篡改（REVOKE） | 安全强度 vs 运维便利 |
