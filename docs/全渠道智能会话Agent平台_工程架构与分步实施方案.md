# 全渠道智能会话 Agent 平台：工程架构与分步实施方案

> 文档性质：工程骨架决策 + 分步实施计划  
> 关联文档：《技术栈决策记录》《开发设计思路与工业级架构原则》《可靠开源组件选型》《部署架构设计思路》  
> 前置结论（已定）：Python 单栈 / 务实分层 / 手写 composition root / 全异步 / 模块化单体  
> 使用方式：每个阶段的"完成定义（DoD）"是准入门槛，未达成不得进入下一阶段

---

## 1. 设计取舍：DDD 的骨架不是目录

四个文件夹（`Domain/Application/Infrastructure/Interface`）只是结果，不是原因。真正让工程站得住的是四条**可被工具强制**的规则：

| # | 规则 | 强制手段 |
|---|---|---|
| R1 | 领域层零框架依赖 | `import-linter` 禁止 import fastapi / sqlalchemy / redis / httpx |
| R2 | 依赖只能指向内层 | `import-linter` layers 契约 |
| R3 | 用例显式化，无隐式注册 | 显式 Handler 类 + composition root 装配 |
| R4 | 基础设施通过 Port 替换 | Protocol 定义在 domain/application，实现放 infrastructure |

**判定标准**：一个概念需要保护 3 个以上不变量时才建聚合；否则就是普通表。这是"务实分层"的落地口径。

---

## 2. 分层模式选择（已定：务实分层）

| 流派 | 结论 | 理由 |
|---|---|---|
| 严格 Clean（全域纯模型 + imperative mapping 双模型） | ❌ | 代码量 +40%，小团队易半途而废，最终两套模型不一致 |
| **务实分层** | ✅ 采用 | 有行为的聚合用纯领域模型；纯数据表（事件、审计、映射、Outbox）直接用 SQLAlchemy 模型 |
| Django Active Record | ❌ | 本系统的价值在治理与状态机，不是 CRUD |

**具体口径**：

```text
纯领域模型（无 ORM）
├─ Conversation / WorldState      ← 有状态转换与不变量
├─ CurrentFact / FactVersion      ← 有版本与冲突规则
├─ Consent / PolicyDecision       ← 有授权与披露规则
└─ ParticipationDecision          ← 有预算与频率约束

直接用 SQLAlchemy 模型
├─ inbound_events / outbox        ← 纯管道数据
├─ audit_log                      ← 只追加
├─ external_resource_mapping      ← 纯映射
└─ identity_link_evidence         ← 证据记录
```

---

## 3. .NET DDD → Python 对照表

| .NET | Python 方案 |
|---|---|
| ASP.NET Core Controller | FastAPI Router（仅协议转换） |
| MediatR `IRequestHandler` | 显式 `CommandHandler` / `QueryHandler` |
| FluentValidation | pydantic v2（接口层）+ 领域不变量（领域层），双层不混用 |
| EF Core `DbContext` | SQLAlchemy 2.0 `AsyncSession` |
| Repository + UnitOfWork | 同，事务边界 = 一个用例 |
| `Microsoft.Extensions.DI` | 手写 composition root |
| Serilog | `structlog` |
| EF Migrations | Alembic |
| xUnit | pytest + pytest-asyncio |
| **ArchUnitNET** | **`import-linter`** |
| HealthChecks | `/health` `/ready` |

---

## 4. 目录骨架

```text
src/nexus/
├─ shared/                          # 跨模块内核，禁止 import 任何 modules
│  ├─ domain/                       # Entity / AggregateRoot / ValueObject / DomainEvent / DomainError
│  ├─ application/                  # UnitOfWork / Command / Query / Handler 基类 / Result
│  └─ infra/                        # 配置、日志、OTel、DB 会话工厂、Outbox relay
│
├─ modules/
│  ├─ identity/
│  │  ├─ domain/                    # Person, Alias, LinkEvidence；不变量与领域事件
│  │  ├─ application/               # ResolveIdentity, MergeIdentities（Handler）+ Port 定义
│  │  ├─ infrastructure/            # ORM models, SqlPersonRepository, 外部 Adapter
│  │  ├─ interface/                 # FastAPI router / 事件消费者 / CLI
│  │  └─ api.py                     # 模块唯一公开出口
│  ├─ conversation/                 # WorldState reducer
│  ├─ knowledge/                    # CurrentFact / Memory Governance / 检索
│  ├─ agent/                        # 参与决策（决策与生成分离）
│  ├─ channel/                      # 渠道适配器（独立进程边界）
│  └─ governance/                   # Consent / Policy / Audit
│
├─ bootstrap/                       # 组合根：api / worker / channel 三个入口
└─ contracts/                       # 由 contracts/*.schema.json 生成，禁止手改
```

### 依赖规则（`.importlinter` 契约，CI 阻断）

```text
1. domain 层禁止 import: fastapi, sqlalchemy, alembic, redis, httpx, openai,
                        pydantic_settings, structlog
2. layers:  interface → application → domain
   infrastructure 独立（只能被 bootstrap 引用）
3. modules 之间：禁止 import modules.X.domain / .infrastructure / .application
   只允许 import modules.X.api
4. shared 禁止 import modules.*
```

---

## 5. 关键约定

| 项 | 约定 |
|---|---|
| 聚合命名 | 名词单数：`Conversation`、`Person`、`FactVersion` |
| 事件命名 | 过去式：`MessageReceived`、`FactSuperseded` |
| Handler | `XxxHandler.handle(command) -> Result[Yyy, DomainError]` |
| Repository | Protocol 放 domain，实现名 `SqlXxxRepository` 放 infrastructure |
| 错误 | 领域层抛 `DomainError` 子类；应用层转 `Result`；接口层映射 HTTP 状态码 |
| 事务 | 一个用例 = 一个事务；领域事件写入 Outbox 与业务写入同事务 |
| 事件发布 | 事务提交后由 relay 从 Outbox 投递到 Redis Streams，禁止在事务内发布 |
| 时间 | 统一注入 `Clock` Port，禁止直接调用 `datetime.now()` |

---

## 6. 分阶段路线

| 阶段 | 目标 | 关键产物 | 完成定义（DoD） | 明确不做 |
|---|---|---|---|---|
| **P0 工程基线** | 让分层成为可执行规则 | pyproject、ruff/mypy strict、4 条 import 契约、pre-commit、CI、契约 codegen | 故意在 domain 里 `import sqlalchemy` → CI 变红；lint+type+test 一条命令跑通 | 不写任何业务逻辑 |
| **P1 内核 + 首个垂直切片** | 证明骨架能承载真实用例 | 聚合/事件/UoW/Result 基类；首批表 + Alembic；`ReceiveCanonicalEvent` 全链路；fixtures | 同一事件投两次只入库一次；非法 Schema 被拒；Outbox 有且仅有一条记录 | 不做决策、不做回复、不接微信 |
| **P2 World State + 参与决策** | "先决策后生成"的前半段 | reducer、状态表、Autonomy Budget、`DecideParticipation` | 回放 fixture 序列决策稳定；hypothesis 属性测试通过 | 不做生成、不做检索 |
| **P3 微信桌面通道** | 打通最脏的一端 | 独立适配器进程、锚点外置、版本自检、三态发送、dry 后端 | dry 全链路可回放；真实群收发；通道崩溃核心不受影响 | 不做人设调优 |
| **P4 生成 + 证据 + 披露** | 回复可控可解释 | Prompt 前缀稳定化、claims 校验、Output Policy Gate、deferred 发送 | 每条回复带 evidence_refs；block 场景被拦；缓存命中率可观测 | 不做长期记忆 |
| **P5 记忆治理 + 检索** | 候选→验证→存储→检索→遗忘 | 候选事实、验证、pgvector、rerank、遗忘链路 | 召回可解释；删除覆盖向量与投影 | 不做知识图谱 |
| **P6 可观测 / 评估 / Console** | 可回放、可比较、可运营 | OTel 链路、Trace 后端、评估集、Web Console | 一次故障能按 trace 复盘 | — |
| **P7 官方通道** | 摆脱桌面依赖 | 企微自建应用 / 微信客服适配器 | 换通道核心零改动 | — |

> **关键设计意图**：P1~P4 全程不接真实微信账号（用 dry 后端 + fixture）。先让"平台"成立，再接"最脆弱的一端"，避免渠道脆弱性污染早期验证。

---

## 6.1 执行进度（2026-10-30）

| 阶段 | 状态 | 说明 |
|---|---|---|
| P0 工程基线 | ✅ | 6 道闸门 + 6 条负向验证全部生效 |
| P1 垂直切片 | ✅ 代码完成 | `alembic upgrade` 与 8 条集成验收待数据库解封 |
| P2 World State | ✅ | reducer（3 字段，属性测试证明幂等/可重放） |
| P2 自治与决策 | ✅ | Autonomy Budget + 规则版参与决策 |
| P3 微信通道 | 🟡 P3-1 完成 | 只读 + dry 发送；UIA 发送、媒体下载待做 |
| P4 生成链路 | 🟡 主体完成 | LLM 抽象 + Prompt 稳定化 + 生成 + 输出门禁；证据提取与用例接线待做 |
| P5 记忆检索 | ⬜ | |
| P6 可观测/Console | ⬜ | |
| P7 官方通道 | ⬜ | |

**尚未接线**：reducer、决策、生成、门禁目前都是独立可测的单元，接入用例层（写回 `conversations.state`、
投递 Outbox）需要在数据库可用后进行——这是 P4 收尾的最后一环。

---

## 7. P0 执行清单（工程基线）

### 7.1 任务

| # | 任务 | 产出 | 说明 |
|---|---|---|---|
| 0-1 | 初始化仓库结构 | `src/nexus/**`、`tests/**`、`scripts/**`、`alembic/**` | 只建骨架与空包 |
| 0-2 | `pyproject.toml` | uv + ruff + mypy strict + pytest 配置 | 单一配置源，不用 setup.py |
| 0-3 | 分层契约 | `.importlinter` 4 条契约 | 本阶段最重要的一件 |
| 0-4 | 契约 codegen | `scripts/gen_contracts.py` → `src/nexus/contracts/` | 由 `contracts/*.schema.json` 生成 pydantic 模型 |
| 0-5 | 质量闸门 | `.pre-commit-config.yaml` | ruff format / ruff check / mypy / import-linter / pytest |
| 0-6 | CI | `.github/workflows/ci.yml` | 与 pre-commit 同命令，单一事实来源 |
| 0-7 | 配置与日志 | `shared/infra/config.py`、`logging.py` | pydantic-settings + structlog |
| 0-8 | 工程说明 | `README.md` | 如何本地起、如何跑测试、如何加新模块 |

### 7.2 完成定义

```text
[ ] ruff / mypy / pytest / import-linter 一条命令全部通过
[ ] 在 modules/*/domain/ 下写 from sqlalchemy import text   → CI 红
[ ] 在 modules/A 下 import modules.B.domain                  → CI 红
[ ] contracts 变更后重新生成类型，漂移检查失败时 CI 红
```

---

## 8. P1 执行清单（首个垂直切片）

### 8.1 切片选择

**`ReceiveCanonicalEvent`（入站事件接收）** 是唯一同时触达四层的用例：

```text
interface   POST /internal/events      （或 Redis Stream 消费者）
   ↓        校验 CanonicalEvent Schema
application ReceiveCanonicalEventHandler
   ↓        幂等检查 → 加载/创建对话 → 写入事件 → 写 Outbox → 提交
domain      Conversation.receive(event)  触发 MessageReceived
   ↓
infrastructure  SqlInboundEventRepository / SqlConversationRepository / OutboxWriter
```

### 8.2 任务

| # | 任务 | 产出 | 要点 |
|---|---|---|---|
| 1-1 | 内核基类 | `shared/domain/*`、`shared/application/*` | Entity/AggregateRoot/DomainEvent/DomainError/Result/UnitOfWork |
| 1-2 | 首批表 | `inbound_events`、`outbox`、`conversations`、`messages` | Alembic 首版迁移；JSONB 存原始事件 |
| 1-3 | 幂等 | `UNIQUE (tenant_id, channel_type, channel_instance_id, idempotency_key)` | `INSERT ... ON CONFLICT DO NOTHING`，据返回值判定是否新事件 |
| 1-4 | 对话聚合 | `Conversation.receive(event)` | 更新最后活跃时间与消息计数；不变量：不可跨 scope |
| 1-5 | Outbox | 与业务写入同事务 | relay 单独进程，至少一次投递 + 消费端幂等 |
| 1-6 | 契约校验 | 接口层用生成的 pydantic 模型 | 领域层不感知 JSON Schema |
| 1-7 | fixtures | `tests/fixtures/` 5 个样本 | 群 @、私聊图片、引用回复、语音、撤回 |
| 1-8 | 测试 | 单元 + 集成（testcontainers） | 见 8.3 |

### 8.3 验收用例

| 用例 | 期望 |
|---|---|
| 同一 `idempotency_key` 投递两次 | 入库 1 条；Outbox 1 条；第二次返回 `duplicate=true` |
| 缺少必填字段 | 400，且不产生任何写操作 |
| `content_parts` 为非法类型组合 | 400，错误信息指向具体字段路径 |
| 不同 `channel_instance_id` 但相同 key | 视为不同事件（key 为渠道内唯一） |
| 数据库写入失败 | 事务整体回滚，Outbox 无残留 |
| 5 个 fixtures 全量回放 | 全部通过 Schema 校验并入库 |

### 8.4 完成定义

```text
[ ] 5 个 fixture 全部可通过 API 投递并入库
[ ] 重复投递幂等成立，且有集成测试覆盖
[ ] Outbox 与业务写入在同一事务（用失败注入测试证明）
[ ] Conversation 聚合有单元测试，且不依赖数据库
[ ] 领域层单元测试数 > 集成测试数
```

---

## 9. 测试策略（分层对应）

| 层 | 手段 | 依赖 |
|---|---|---|
| domain | 纯单元测试，无 IO | 无 |
| application | 用 Fake Port 替换 Repository / Clock / Model Provider | 无 |
| infrastructure | 集成测试，testcontainers 起真 PG / Redis | Docker |
| interface | 契约测试（schemathesis 按 OpenAPI） | 运行中服务 |
| 端到端 | dry 通道 + fixture 回放 | 全套 |

> 原则：**领域测试不上数据库**。一旦发现某个领域测试需要连库，说明建模边界错了。

---

## 10. 延后与不做

| 项 | 原因 |
|---|---|
| 微服务拆分 | 单机部署；模块边界已隔离，拆分只需搬包 |
| 事件溯源（Event Sourcing） | 复杂度高；Outbox + 状态表足够 |
| 通用 DI 容器 | 手写 composition root 已够，超过约 30 个服务再评估 |
| 知识图谱 / 图数据库 | 需先有 Memory Governance 与候选验证流程 |
| 多租户隔离逻辑 | P0 单租户，但表结构保留 `tenant_id` / `workspace_id` |
| 前端 | P0 阶段只用 CLI 与 curl 验证 |

---

## 11. 待确认

| 事项 | 影响 |
|---|---|
| 仓库是否使用 monorepo 单仓 | 影响 CI 与发布方式 |
| CI 平台（GitHub Actions / 自建） | 影响 P0 的落地形式 |
| 是否接受 mypy strict 的初期摩擦 | 影响开发速度，但决定了后期维护成本 |
