# 全渠道智能会话 Agent 平台：数据库设计 v1

> 文档性质：表结构设计（v1 初版，随领域模型演进）  
> 适用范围：PostgreSQL 17 + pgvector  
> 上游依据：《开发设计思路》数据模型章节、《技术栈决策记录》DR-005  
> 本文保留逐表设计和删除语义。部署库版本需查询其 Alembic revision；仓库实现见 [迁移目录](../alembic/versions)。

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
├─ inbound_events         0001
├─ conversations          0001
├─ messages               0001
├─ autonomy_budgets       0002
├─ chat_actions           0002   决策与行为的审计流
├─ social_deliveries      21c045e7ae9f / 092e4f70c0cd   回采确认与回复来源
├─ social_delivery_sources 092e4f70c0cd   一条回复所用的消息来源集合
├─ agent_preference_sources 97e45914627e  学习偏好的消息来源
└─ agent_reflection_sources 97e45914627e  反思输入的消息来源

conversation（情节记忆扩展，64bbce645b21）
├─ episode_records        有来源、时间、主体与披露等级的事件
├─ episode_sources        实际用户确认来源，message_id 唯一
├─ episode_source_blocks  不含正文的私密/过期/遗忘阻断标记
├─ episode_privacy        原会话原用户的保密声明
└─ episode_usage          不含正文的实际分类调用用量与成本

knowledge（知识）
├─ fact_records           0003
├─ memory_candidates      0003
├─ forget_requests        0003
├─ embeddings             0003
└─ commitment_records     fdf0c3a9615b / 1d014271ae20  当前会话内确认的承诺账本

identity（身份）
├─ persons                0002
├─ channel_identities     0002
└─ identity_aliases       0002 创建，c3d4e5f6a7b8 移除

access（权限与准入）
├─ access_roles           0008   谁有资格下指令（creator / operator；缺席即 member）
├─ chat_grants            0008   她能跟谁说话（allow / deny，同一会话至多一条 active）
├─ admin_commands         0008   指令提议与确认（单次消费，见《权限与准入 AC1–AC8》）
└─ access_policy_state    0008   初始化标记、allowlist_enabled、频率熔断与策略版本/ETag

governance（治理）
├─ consent_ledger         目标设计
└─ audit_log              0003

platform（平台）
├─ channel_instances      目标设计
├─ external_resource_mapping 目标设计
└─ cost_ledger            目标设计

shared（跨模块）
└─ outbox                 0001
```

W6-R2 加入来源谱系与回采因果扩展，详见 §4「W6-R2 来源谱系补充」；它们不改变跨语言契约。

### 2.2 已落库设计对应的仓库迁移

| 创建迁移 | 表（按版本归组） |
|---|---|
| [0001_init](../alembic/versions/0001_init.py) | `conversations`、`inbound_events`、`messages`、`outbox` |
| [0002_identity_conversation_runtime](../alembic/versions/0002_identity_conversation_runtime.py) | `persons`、`channel_identities`、`identity_aliases`、`autonomy_budgets`、`chat_actions` |
| [0003_knowledge_audit](../alembic/versions/0003_knowledge_audit.py) | `fact_records`、`memory_candidates`、`forget_requests`、`embeddings`、`audit_log` |
| [0005_mind_state](../alembic/versions/0005_mind_state.py) | `agent_moods`、`relationship_states`、`agent_thoughts`、`agent_reflections` |
| [0006_mind_dynamics](../alembic/versions/0006_mind_dynamics.py) | `nudge_log` |
| [0007_agent_preferences](../alembic/versions/0007_agent_preferences.py) | `agent_preferences` |
| [0008_access_control](../alembic/versions/0008_access_control.py) | `access_policy_state`、`access_roles`、`admin_commands`、`chat_grants` |
| [092e4f70c0cd_w6_r2_response_source_links](../alembic/versions/092e4f70c0cd_w6_r2_response_source_links.py) | `social_delivery_sources` |
| [21c045e7ae9f_source_backed_social_names_and_](../alembic/versions/21c045e7ae9f_source_backed_social_names_and_.py) | `social_relationships`、`social_deliveries`、`social_names` |
| [64bbce645b21_source_backed_episode_memory](../alembic/versions/64bbce645b21_source_backed_episode_memory.py) | `episode_usage`、`episode_privacy`、`episode_records`、`episode_source_blocks`、`episode_sources` |
| [7f9cbbbf694e_w6_r2_persistent_conversation_tasks](../alembic/versions/7f9cbbbf694e_w6_r2_persistent_conversation_tasks.py) | `conversation_task_lanes`、`conversation_tasks` |
| [97e45914627e_w6_r2_memory_source_lineage](../alembic/versions/97e45914627e_w6_r2_memory_source_lineage.py) | `agent_preference_sources`、`agent_reflection_sources` |
| [b2c3d4e5f6a7_person_summaries](../alembic/versions/b2c3d4e5f6a7_person_summaries.py) | `person_summaries` |
| [c0a1b2c3d4e5_c0_cross_session_memory](../alembic/versions/c0a1b2c3d4e5_c0_cross_session_memory.py) | `person_encounters` |
| [d1a2b3c4e5f6_d1_agent_knowledge](../alembic/versions/d1a2b3c4e5f6_d1_agent_knowledge.py) | `agent_knowledge` |
| [d4e5f6a7b8c9_agent_stickers](../alembic/versions/d4e5f6a7b8c9_agent_stickers.py) | `agent_stickers` |
| [f4c5d6e7f8a9_f4_person_aliases](../alembic/versions/f4c5d6e7f8a9_f4_person_aliases.py) | `person_aliases` |
| [fb05aa999fd4_w6_r2_llm_ledger_and_memory_source_](../alembic/versions/fb05aa999fd4_w6_r2_llm_ledger_and_memory_source_.py) | `llm_calls`、`memory_source_invalidations` |
| [fdf0c3a9615b_memory_provenance_and_commitments](../alembic/versions/fdf0c3a9615b_memory_provenance_and_commitments.py) | `commitment_records` |

上述列出建表版本。字段变更、删除及索引以完整迁移链为准。人物别名现存 person_aliases；熟人接触事件派生 person_summaries。逐表说明保留初版目标，实施状态以本节为准。

## 3. 逐表设计

SQL 示例保留初版字段与删除设计。§3.3 的早期事实唯一键后来引入 scope 与集合值。§3.7 的身份表在 0002 建立，identity_aliases 后经迁移删除。§3.8 的 audit_log 在 0003 建立，consent_ledger 和 §3.9 的 channel_instances 属于目标设计。核对实际索引和级联删除时，应以 §2.2 的创建迁移及其后续修订为准。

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
    source_message_id   TEXT,       -- 0009；旧行为空，新候选必须提供当前说话人的消息 ID
    source_ref          TEXT,       -- 来源会话 ID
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

### 3.4.1 `commitment_records`（`fdf0c3a9615b` / `1d014271ae20`）

只保存用户明确要求且**二次确认**的承诺；记录按 `conversation_id` 隔离，群聊记录不会被其它群或私聊检索。`source_message_id` 与 `source_quote` 追溯原始请求；完成状态另记确认完成的消息来源。

```sql
CREATE TABLE commitment_records (
    commitment_id             TEXT PRIMARY KEY,
    tenant_id                 TEXT NOT NULL,
    workspace_id              TEXT,
    conversation_id           TEXT NOT NULL,
    created_by_identity_id    TEXT NOT NULL REFERENCES channel_identities(identity_id) ON DELETE CASCADE,
    created_by_channel_user_id TEXT NOT NULL,
    debtor_channel_user_id    TEXT,
    debtor_label              TEXT NOT NULL,
    creditor_channel_user_id  TEXT,
    creditor_label            TEXT NOT NULL,
    obligation                TEXT NOT NULL,
    source_message_id         TEXT NOT NULL,
    source_quote              TEXT NOT NULL,
    status                    TEXT NOT NULL,
    requested_at              TIMESTAMPTZ NOT NULL,
    confirmed_at              TIMESTAMPTZ,
    completed_at              TIMESTAMPTZ,
    completion_message_id     TEXT,
    completion_quote          TEXT,
    created_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

`awaiting_confirmation` 记录不进入 Prompt；仅由原发起人在 TTL 内回复确认才转为 `open`。用“结清：谁欠谁：事项”匹配唯一未完成记录后，状态转为 `completed` 并保存完成来源。遗忘按创建者身份物理删除其记录；`conversation_id` 是检索与披露的硬边界。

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

### 3.10 `access_roles` / `chat_grants` / `admin_commands` / `access_policy_state`（0008）

权限与准入的四张表由 `access` 模块拥有。迁移只建结构；创造者绑定与旧环境白名单的一次性导入由启动事务完成，
数据库之后是名单策略的权威来源。

```text
access_roles(
    role_id TEXT PK, tenant_id TEXT NOT NULL, channel_instance_id TEXT NOT NULL,
    channel_user_id TEXT NOT NULL, identity_id TEXT NOT NULL,
    role TEXT CHECK (creator | operator), source TEXT CHECK (bootstrap | command | cli),
    granted_by TEXT NULL, granted_at TIMESTAMPTZ NOT NULL, revoked_at TIMESTAMPTZ NULL
)

chat_grants(
    grant_id TEXT PK, tenant_id TEXT NOT NULL, channel_instance_id TEXT NOT NULL,
    chat_id TEXT NOT NULL, kind TEXT CHECK (direct | group),
    effect TEXT CHECK (allow | deny), display_name TEXT NULL,
    source TEXT CHECK (seed_env | command | cli), created_by TEXT NULL,
    created_at TIMESTAMPTZ NOT NULL, revoked_at TIMESTAMPTZ NULL, revoked_by TEXT NULL
)

admin_commands(
    command_id TEXT PK, tenant_id TEXT NOT NULL, channel_instance_id TEXT NOT NULL,
    actor_type TEXT CHECK (channel_user | console_user), actor_identity_id TEXT NOT NULL,
    actor_channel_user_id TEXT NULL, conversation_id TEXT NOT NULL, source_message_id TEXT NOT NULL,
    action TEXT NOT NULL, target_chat_id TEXT NULL, target_kind TEXT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb, status TEXT NOT NULL, resolution TEXT NULL,
    requested_at TIMESTAMPTZ NOT NULL, expires_at TIMESTAMPTZ NOT NULL,
    resolved_at TIMESTAMPTZ NULL, resolved_by_message_id TEXT NULL
)

access_policy_state(
    tenant_id TEXT, channel_instance_id TEXT,  -- composite PK
    bootstrap_complete BOOLEAN NOT NULL DEFAULT false,
    allowlist_enabled BOOLEAN NOT NULL DEFAULT false,
    admin_blocked_until TIMESTAMPTZ NULL,
    version INTEGER NOT NULL DEFAULT 0, updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
```

`access_roles`、`chat_grants` 各以部分唯一索引保证同一主体至多一条 active 记录；
`admin_commands` 以来源消息唯一键、待确认命令唯一索引和 `resolved_by_message_id` 唯一索引分别保证提议、
待确认与确认消息幂等。有效期、角色、来源、动作、状态及会话类型均由数据库 CHECK 约束。
确认消费、名单/角色变更、审计和策略版本递增在一个事务内完成。详细能力矩阵见
[权限与准入 AC1–AC8](20-会话能力/全渠道智能会话Agent平台_权限与准入_AC1-AC8.md)。

---

## 4. 跨表约定

### P5-R7 情节记忆补充

事件属于 conversation，不把临时饮食写入稳定偏好，不在 knowledge 读取 messages。
`episode_records`：主键 `episode_id`，保存租户/渠道类型/实例、subject identity/渠道用户、
来源会话、来源消息、可选助手问题、原文/问题打码副本、日期锚点、写入/最后确认时间、
确认次数、category、visibility、expires_at。确认次数限定 1–8，时间不得倒退；
类别闭集 meal/leisure/significant/other，可见性 public/private。
按主体、身份与到期时间建索引；来源 FK 在删除原消息/会话时 CASCADE。

`episode_sources` 用 `message_id` 主键保证一条来源不重复强化，事件 FK CASCADE。
`episode_source_blocks` 只保存 message_id、tenant_id 与 private/expired/forgotten 机器码；
阻断优先级不从过期/遗忘降回 private，防止旧消息复活。
`episode_privacy` 主键为会话与渠道用户二元组，保密声明仅由原用户解除，解除不更新旧秘密。
`episode_usage` 保存模型、三项 token 用量、整数微美元成本和调用时钟，
包含未形成事件的调用；无原文，纳入预算/统计/trace，遗忘不删除成本审计。

`embeddings.object_type` 增加应用使用值 episode；仍含 model_id/revision 参与唯一键。
清理事件与来源/派生回复向量在同一事务内完成。自然清理保留无内容来源阻断，
显式遗忘同样阻断原用户消息和原会话的 Agent 旧回复，不能从原文/复述再次检索。
详细边界见[情节记忆与情境披露](20-会话能力/全渠道智能会话Agent平台_情节记忆与情境披露_P5-R7.md)。

### W6-R1 微信社交补充（21c045e7ae9f）

- `social_names`：消息来源 FK/主键，租户/渠道/实例/Agent/用户/原会话、称呼、
  accepted/private、来源时钟。非空拒绝名称是禁止项，空名称拒绝表示整体撤回；
  读取使用消息三元游标，私聊名称不会进入群。
- `social_relationships`：tenant/type/instance/agent/user 五元主键，
  familiarity/warmth/attitude、有效对话段次数、最近实采互动和冷落截止时间。
  范围与计数由 CHECK 守卫；旧作用域不明确的状态不继承。
- `social_deliveries`：response_id 主键，目标消息与原会话 FK，同作用域人物、
  实发 parts、已回采 ID、appraisal、入队/确认时钟及 pending/delivered/expired 闭集。
  `track_relationship=false` 时只记录回采因果，不推进关系；分条全量实际回采才标 delivered，
  确认/到期后清匹配正文。
- `social_delivery_sources`：response_id + message_id 主键/FK。回复入 Outbox 时记录目标、
  批内消息、记忆／证据中实际使用的消息来源；只有回采确认后，来源与 Agent 回采消息才形成
  可用的因果关联。任一来源被纠正／遗忘时，关联回采消息不再进入近期历史、语义召回或证据池。
- `agent_preference_sources`：agent_id/topic_key/message_id 复合主键；记录推荐者和观察时间，
  FK 关联学习偏好及原始消息。读偏好时按消息所属 tenant/channel scope 与
  `episode_source_blocks`过滤，并从未失效的来源重算推荐者，不能让一个已纠正的旧推荐继续凑足交叉验证。
- `agent_reflection_sources`：reflection_id/message_id 复合主键/FK。每条反思链接到生成反思时
  实际使用的非Agent消息；读时若任一来源被阻断、或来源与当前租户／渠道范围不符，就不注入该反思。
  旧无来源行在启用纠正保护时不注入；不得仅靠合并相似文本猜来源。
- 删会话/消息级联删除相关命名与交付来源记录，不擅自把跨会话关系当会话所有物。
  主体遗忘则按身份完整作用域删除关系、命名、待确认与私密印象，
  并清理含被忘名称的消息/事件向量与来源事件，阻断旧消息召回复活。
  成本审计保留，原始消息不做无差别删除。

详见[可信身份与微信社交学习](20-会话能力/全渠道智能会话Agent平台_可信身份与微信社交学习_W6-R1.md)。

### W6-R2 来源谱系补充（97e45914627e / 092e4f70c0cd）

- `agent_preference_sources`复合主键`(agent_id, topic_key, message_id)`；保存推荐者和观察时间，
  FK关联学习偏好及原始消息。纠正／遗忘 fence写入后，查询通过消息所属会话范围与
  `episode_source_blocks`过滤，并从未失效来源重算推荐者，避免已撤销的推荐继续凑足交叉验证。
- `agent_reflection_sources`复合主键`(reflection_id, message_id)`；一条反思保留其输入消息来源。
  读取按同租户／渠道实例过滤；任一来源被阻断时整条反思不再注入。历史无来源反思在纠正保护模式下不读取。
- `social_deliveries.track_relationship`区分“记录回采因果”和“更新社交关系”；保护开启而关系记忆关闭时，
  前者仍可使用、后者必须为false。`social_delivery_sources`以(response_id,message_id)关联Outbox回复实际使用的消息来源。
  `track_question_obligation`（迁移`7164c1004bf7`）只在有界会话段开关开启时写入；完整分条回采后，
  明显问句才用实际Agent消息ID生成不含正文的待答状态。模糊回采不猜来源、不推进delivered。
- 来源关联只存ID，不复制正文。已确认Agent回采消息若其任一来源被纠正／遗忘，则近期历史、
  向量召回与claim evidence都排除该回采；没有可靠delivery关联的遗留Agent消息仅在纠正保护模式下排除。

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
| `commitment_records` | **物理删除**（按创建者身份；支持谓词 `commitment`） | 承诺来源和参与者信息属于用户记忆 |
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
