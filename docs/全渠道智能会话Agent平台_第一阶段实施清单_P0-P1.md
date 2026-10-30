# 全渠道智能会话 Agent 平台：第一阶段实施清单（P0 + P1）

> 文档性质：可执行任务清单（非设计文档）  
> 上游文档：《工程架构与分步实施方案》《技术栈决策记录》  
> 阶段目标：**两周内得到一个"能跑、能测、能回放"的最小系统**，且分层约束由 CI 强制  
> 执行原则：任务按编号顺序执行；未达完成定义（DoD）不得进入下一阶段

---

## 执行状态（2026-10-30）

| 范围 | 状态 |
|---|---|
| P0 工程基线（9 项） | ✅ 完成，6 条负向验证全部生效 |
| P1-1 ~ P1-10 | ✅ 代码完成；53 个测试、6 道闸门全绿 |
| P1-11 端到端 + 8 条集成验收 | ⏸ **阻塞**：本机无 Docker / PostgreSQL |
| `alembic upgrade head` 实跑 | ⏸ 同上 |

**阻塞项清单（解封后必须逐条补齐）**：

```text
[ ] alembic upgrade head 实跑通过，downgrade 可回滚
[ ] 8 条集成验收用例（幂等 / scope 回滚 / 乱序 / 失败注入 / fixture 回放）
[ ] POST /internal/events 端到端：入库 + Outbox 各一条
[ ] 重复投递返回 duplicate=true 且三张表行数不变
```

**实施过程中与原计划的偏离（已确认）**：

1. `messages` 的 `(conversation_id, channel_sequence)` 改为**非唯一索引**——与 I2 冲突，去重归幂等键。
2. Outbox 表与 relay 移到 `shared/infra/outbox.py`——平台级模式，且 `import-linter` 会强制。
3. 契约移除 `sensitivity` / `retention_class` 默认值——默认值属于适配器策略。
4. 新增 `scripts/lint_imports.py`——Windows 重定向下 import-linter 会因 cp936 假性失败。

---

## 0. 阶段总览

```text
P0 工程基线（Day 1-3）
  └─ 目的：让"分层"变成 CI 里会变红的规则，而不是文档里的口号

P1 首个垂直切片（Day 4-12）
  └─ 目的：用 ReceiveCanonicalEvent 穿透四层，同时验证管道与建模

缓冲与复盘（Day 13-14）
  └─ 目的：核对假设、修正契约、调整下一阶段范围
```

### 阶段交付物（最终应存在的东西）

```text
nexus/
├─ src/nexus/
│  ├─ shared/{domain,application,infra}/
│  ├─ modules/conversation/{domain,application,infrastructure,interface}/ + api.py
│  ├─ bootstrap/{api.py,worker.py,container.py}
│  └─ contracts/                      # codegen 产物，禁止手改
├─ tests/
│  ├─ unit/                           # 领域与应用层，零 IO
│  ├─ integration/                    # testcontainers
│  └─ fixtures/                       # 5 个事件样本
├─ contracts/                         # 已存在的三份 JSON Schema（上游真源）
├─ alembic/versions/*.py
├─ scripts/{gen_contracts.py,replay_fixtures.py}
├─ pyproject.toml
├─ .importlinter
├─ .pre-commit-config.yaml
├─ .workflow/ci.yml                   # Gitee CI（文件名以平台当前产品为准）
└─ README.md
```

---

## 1. P0 工程基线（Day 1-3）

### 1.1 任务清单

| # | 任务 | 涉及文件 | 验收方式 | 预估 |
|---|---|---|---|---|
| P0-1 | 初始化 Git 仓库并关联 Gitee 远程 | `.gitignore` | `git remote -v` 能看到 origin | 0.5h |
| P0-2 | 建立 Python 工程配置 | `pyproject.toml` | `uv sync` 成功；`uv run python -V` 为 3.12 | 2h |
| P0-3 | 建立目录骨架（空 `__init__.py`） | `src/nexus/**`、`tests/**` | 目录结构与第 0 节一致 | 1h |
| P0-4 | **编写 4 条分层契约** | `.importlinter` | 见 1.2 的负向验证 | 2h |
| P0-5 | 契约 codegen 脚本 | `scripts/gen_contracts.py` | 由 `contracts/*.schema.json` 生成 `src/nexus/contracts/`；重复执行结果一致 | 3h |
| P0-6 | pre-commit 闸门 | `.pre-commit-config.yaml` | 提交时自动跑 ruff / mypy / import-linter | 2h |
| P0-7 | Gitee CI | `.workflow/ci.yml` | 推送到 Gitee 后流水线绿灯 | 3h |
| P0-8 | 配置与日志基线 | `src/nexus/shared/infra/{config,logging,clock}.py` | `Settings` 能从环境变量读取；日志输出 JSON | 2h |
| P0-9 | 工程说明 | `README.md` | 新人按文档 30 分钟内能跑通测试 | 1h |

**时间盒合计约 16 小时**，留 1 天缓冲。

### 1.2 分层契约内容（P0 的核心）

```ini
[importlinter]
root_packages = nexus

[importlinter:contract:1-domain-pure]
name = domain 层不得依赖任何框架
type = forbidden
source_modules = nexus.modules.*.domain, nexus.shared.domain
forbidden_modules = fastapi, sqlalchemy, alembic, redis, httpx, openai,
                    pydantic_settings, structlog

[importlinter:contract:2-layers]
name = 依赖只能指向内层
type = layers
layers =
    nexus.modules.*.interface
    nexus.modules.*.application
    nexus.modules.*.domain

[importlinter:contract:3-module-boundary]
name = 模块之间只能通过 api 调用
type = forbidden
source_modules = nexus.modules
forbidden_modules = nexus.modules.*.domain, nexus.modules.*.application,
                    nexus.modules.*.infrastructure
allow_indirect_imports = True
# 例外：nexus.modules.X.api 允许被其他模块引用

[importlinter:contract:4-shared-independent]
name = shared 不得依赖任何模块
type = forbidden
source_modules = nexus.shared
forbidden_modules = nexus.modules
```

> 说明：`import-linter` 的 `forbidden` + `allow_indirect_imports` 组合需要按实际版本微调，**以"负向验证通过"为准，不以配置写对为准**。

### 1.3 负向验证（P0 的真正验收）

```text
[ ] 在 src/nexus/modules/conversation/domain/ 下临时写 from sqlalchemy import text
      → 本地 pre-commit 失败，CI 失败
[ ] 在 src/nexus/shared/domain/ 下临时写 import nexus.modules.conversation.domain.xxx
      → 失败
[ ] 在 src/nexus/modules/conversation/application/ 下临时写
      from nexus.modules.conversation.infrastructure.xxx import Xxx
      → 失败
[ ] 在 src/nexus/modules/conversation/ 下临时写
      from nexus.modules.identity.domain.xxx import Xxx
      → 失败
[ ] 临时把 contracts/*.schema.json 改一个字段但不重新生成
      → CI 的漂移检查失败
[ ] 以上全部撤销后，全绿
```

**只有这 6 条都验证过，P0 才算完成。** 分层约束没被验证过，等于没有。

### 1.4 CI 阶段划分（Gitee）

```text
stage: lint      ruff format --check / ruff check / import-linter
stage: type      mypy（strict）
stage: unit      pytest tests/unit             ← 零 IO，无需 Docker
stage: contract  pytest tests/contract         ← Schema + fixtures，无需 Docker
```

**不在 Gitee CI 里跑集成测试**：`testcontainers` 需要 Docker/DinD，托管 CI 通常不提供。集成测试放本地或自建 runner（`tests/integration`，标记 `@pytest.mark.integration`，默认跳过）。

---

## 2. P1 首个垂直切片（Day 4-12）

### 2.1 切片定义

```text
POST /internal/events  （或 Redis Stream 消费者）
   │  1. 用 codegen 的 pydantic 模型校验 CanonicalEvent
   ▼
ReceiveCanonicalEventHandler            [application]
   │  2. 幂等检查
   │  3. 加载 Conversation 聚合
   │  4. conversation.receive(event)     [domain] ← 三条不变量在此
   │  5. 写入 inbound_events / messages
   │  6. 写 Outbox（同事务）
   │  7. commit
   ▼
SqlInboundEventRepository / SqlConversationRepository / OutboxWriter  [infrastructure]
```

### 2.2 领域不变量（切片的"建模"部分）

| # | 不变量 | 违反时的行为 |
|---|---|---|
| I1 | 同一 `(tenant, channel_instance, idempotency_key)` 只允许一条入站事件 | 返回 `duplicate=true`，不产生任何副作用，**不报错** |
| I2 | 同一会话内 `channel_sequence` 必须单调；乱序事件入库但不推进 `last_sequence` | 事件标记 `out_of_order`，不影响状态 |
| I3 | 事件 scope 必须与会话一致（`tenant/workspace/channel_type/channel_instance/conversation_id`） | `DomainError(ScopeMismatch)`，接口层返回 409，**不入库** |

> **I1 与 I2 是两个不同问题，禁止合并实现**：幂等是"重复投递"，乱序是"顺序颠倒"。混在一起做会导致既去重错误、又丢消息。

### 2.3 表结构（首批 4 张，Alembic 首版迁移）

```text
inbound_events
  event_id            text primary key
  tenant_id           text not null
  workspace_id        text
  channel_type        text not null
  channel_instance_id text not null
  conversation_id     text not null
  message_id          text
  event_type          text not null
  occurred_at         timestamptz not null
  received_at         timestamptz not null default now()
  idempotency_key     text not null
  payload             jsonb not null
  unique (tenant_id, channel_instance_id, idempotency_key)

conversations
  conversation_id     text primary key
  tenant_id           text not null
  workspace_id        text
  channel_type        text not null
  channel_instance_id text not null
  kind                text not null
  title               text
  message_count       integer not null default 0
  last_sequence       bigint
  last_activity_at    timestamptz
  state               jsonb not null default '{}'   -- 留给 P2 的 reducer
  version             integer not null default 0    -- 乐观锁

messages
  message_id          text primary key
  conversation_id     text not null references conversations
  channel_sequence    bigint
  sender_channel_user_id text not null
  content             jsonb not null
  occurred_at         timestamptz not null
  unique (conversation_id, channel_sequence) where channel_sequence is not null

outbox
  id                  bigserial primary key
  aggregate_type      text not null
  aggregate_id        text not null
  event_type          text not null
  payload             jsonb not null
  created_at          timestamptz not null default now()
  published_at        timestamptz
  attempts            integer not null default 0
  next_attempt_at     timestamptz not null default now()
  index (published_at, next_attempt_at)
```

### 2.4 任务清单

| # | 任务 | 涉及文件 | 验收 | 预估 |
|---|---|---|---|---|
| P1-1 | 领域基类 | `shared/domain/{entity,aggregate,event,errors}.py` | 单元测试覆盖基类行为 | 4h |
| P1-2 | 应用基类 | `shared/application/{result,uow,handler}.py` | `Result` 的 ok/err 分支均有测试 | 4h |
| P1-3 | 迁移脚本 | `alembic/versions/0001_init.py` | `alembic upgrade head` 成功；`downgrade` 可回滚 | 6h |
| P1-4 | Conversation 聚合 | `modules/conversation/domain/conversation.py` | **纯单元测试**：I1/I2/I3 各至少 2 个用例 | 8h |
| P1-5 | 事件接收用例 | `modules/conversation/application/receive_event.py` | Fake Repository 下单测通过；错误路径有测试 | 8h |
| P1-6 | 仓储实现 | `modules/conversation/infrastructure/*.py` | 集成测试通过（真 PG） | 6h |
| P1-7 | Outbox 写入与 relay | `shared/infra/outbox.py`、`bootstrap/worker.py` | 事务失败时无残留；relay 至少一次投递 | 6h |
| P1-8 | 接口层 | `modules/conversation/interface/http.py` | OpenAPI 可见；错误码映射正确 | 4h |
| P1-9 | fixtures | `tests/fixtures/*.json`（5 个） | 全部通过 Schema 校验 | 3h |
| P1-10 | 回放脚本 | `scripts/replay_fixtures.py` | 一条命令回放并打印结果摘要 | 3h |
| P1-11 | 端到端演示 | `README.md` 的"回放演示"章节 | 按文档操作可在 5 分钟内复现 | 2h |

**时间盒合计约 54 小时**，约 9 个工作日，留 1~2 天缓冲。

### 2.5 五个 fixture 的定义

| # | 场景 | 关键点 |
|---|---|---|
| F1 | 微信群内 @ 我 | `conversation.kind=group`、`mentions` 含 `is_self` 目标、`channel_sequence` 正常 |
| F2 | 私聊发图片 | `content_parts` 仅 `image` 类型，`media_ref` 为平台引用 |
| F3 | 群内引用回复我 | `content_parts` 含 `quote`，`reply_to.message_id` 存在 |
| F4 | 语音消息 | `audio` part 带 `duration_seconds`，`transcript` 缺失（尚未 ASR） |
| F5 | 撤回事件 | `event_type=message.recalled`，`content_parts` 为 `system` |

### 2.6 验收用例（集成测试）

```text
[ ] F1 投递 → inbound_events 1 条、messages 1 条、outbox 1 条
[ ] F1 重复投递 → 第二次返回 duplicate=true，三张表行数不变
[ ] 不同 channel_instance_id + 相同 idempotency_key → 视为两条独立事件
[ ] 少字段的事件 → 400，且三张表均无写入
[ ] 事件 conversation_id 与他人 scope 不一致 → 409，三张表均无写入
[ ] 乱序事件（sequence 小于 last_sequence）→ 入库成功、last_sequence 不变
[ ] 模拟 DB 写入失败 → 事务回滚，outbox 无残留
[ ] 5 个 fixture 顺序回放 → 全部成功，最终 message_count 与输入条数一致
```

### 2.7 阶段 DiD（完成定义）

```text
[ ] ruff / mypy strict / import-linter / unit / contract 在 Gitee CI 全绿
[ ] 6 条负向验证全部通过（P0 的 1.3）
[ ] 8 条集成验收用例全部通过（P1 的 2.6）
[ ] 领域层单元测试数量 > 集成测试数量
[ ] 领域层单测执行时不连接任何外部服务（可用 --disable-socket 证明）
[ ] scripts/replay_fixtures.py 一条命令跑完并输出摘要
[ ] README 中"从零到回放成功"的步骤经他人（或隔天自己）照做可复现
```

---

## 3. Day 13-14：复盘与调整

| 事项 | 产出 |
|---|---|
| 校验 `contracts/` 三份 Schema | 列出被真实 fixture 推翻的字段，形成修订记录 |
| 校验分层是否真起作用 | 记录"想跨层但被拦住"的次数，判断契约是否过严/过松 |
| 估算校准 | 对比预估与实际耗时，修正 P2 的时间盒 |
| 决定 P2 范围 | 确认 reducer 只做 3 个字段，不扩大 |

---

## 4. 本阶段明确不做

```text
✗ 任何 LLM 调用            （P2 之后）
✗ 任何微信/通道接入         （P3）
✗ 参与决策、回复生成
✗ 记忆、检索、向量
✗ Web Console / 前端
✗ 多租户隔离逻辑（表结构保留 tenant_id，但不实现隔离规则）
✗ Docker / docker-compose（本阶段只需本地 PG，或用 testcontainers 临时起）
✗ 微服务拆分、事件溯源
```

---

## 5. 风险与预案

| 风险 | 预案 |
|---|---|
| `import-linter` 的 `forbidden` + 通配匹配不达预期 | 退化为 `layers` + 显式 `source_modules` 列表；宁可配置笨一点，也要验证通过 |
| codegen 出的 pydantic 模型与手写类型冲突 | 约定 `nexus/contracts/` 为生成区，`.gitattributes` 标记；类型只从生成区导入 |
| Gitee CI 不支持某些镜像或缓存 | 流水线只跑无 Docker 的测试；依赖用 uv 本地缓存 |
| mypy strict 在 SQLAlchemy 2.0 上摩擦大 | 允许 `infrastructure` 层模块级豁免 + `TODO(deadline=…)`；domain/application 层不许豁免 |
| 时间盒超期 | 触发条件：Day 7 未完成 P1-1~P1-4 → 砍 P1-9/P1-10，用 3 个 fixture 先走通 |

---

## 6. 一句话检查点

> **Day 7 结束时，应能回答一个问题：把一个事件 POST 进去，它会不会被重复入库？**
>
> 能答"不会，而且我有测试证明" —— 阶段成功。  
> 只能答"应该不会" —— 阶段失败，砍范围，不许增加功能。
