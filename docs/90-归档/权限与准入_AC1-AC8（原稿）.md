# 全渠道智能会话 Agent 平台：权限与准入（AC1–AC8）

冻结于 2026-11-26。保留旧章节编号及当时的判断。[现行入口](../20-会话能力/全渠道智能会话Agent平台_权限与准入_AC1-AC8.md) · [章节迁移对照](README.md)。

> 文档性质：能力设计方案（先定契约，再分八期落地）
> 上游依据：[开发进度追踪](../全渠道智能会话Agent平台_开发进度追踪.md)、[数据库设计 v1](../全渠道智能会话Agent平台_数据库设计_v1.md)、[微信聊天功能开发清单 W1–W4](微信聊天功能开发清单_W1-W4（原稿）.md)
> 目标场景：创造者通过**私聊指令**用 wxid / 会话名管理「她能跟谁说话」（白名单 / 黑名单），
> 并且知道「对方是造我的人」。

---

## 0. 先核对现状（重要，避免按错误前提动工）

**NexusCoreAgent 里没有权限模块。** 现在跟"谁能跟她说话"有关的只有三样，都不是权限系统：

| 现有物 | 位置 | 它实际是什么 | 缺什么 |
|---|---|---|---|
| `NEXUS_CHANNEL_WHITELIST` | 通道进程环境变量 → [config.py](../../channels/wechat_desktop/src/nexus_channel_wechat/config.py) | **采集**白名单：不在里面的会话压根不读库 | 只能手改 `.env` + 重启；平台侧完全不知道有这回事；没有黑名单、没有加减、没有留痕 |
| `channel_identities` | [identity/infrastructure/models.py](../../src/nexus/modules/identity/infrastructure/models.py) | 渠道坐标 → 内部身份的确定性派生 | 没有任何"角色"属性 |
| `chat_actions` | [conversation/infrastructure/models.py](../../src/nexus/modules/conversation/infrastructure/models.py) | 决策审计流，兼作"这条消息决策过没有"的标记 | 不是准入策略的数据源 |

你说的"搭好了"的部分在 **fishDev**（老项目）：`fishbot/config.py` 的 `is_owner` / `owner_nickname` /
`owner_title="老板"`，`fishbot/whitelist.py` 的"按会话名加减、自动解析成 id、只改 TOML 的 chats 一项"，
`fishbot/panel.py` 的管理面板，以及 `Pipeline._reload_whitelist()` 的**按文件 mtime 热重载**。
那些是**文件配置 + 本地控制台**，没有指令通道、没有确认协议、没有审计、也没有"谁有资格下指令"的判定。
本方案把它们升级成 NexusCore 里的正式能力，而不是把旧做法搬过来。

一句话结论：**要做的是从零建一个 `access` 模块**（角色 + 准入名单 + 指令通道），
而不是"给已有的权限模块接个微信入口"。

---

## 1. 调研：这个场景别人怎么做

结论先写：**没有一家成熟的实现是"让模型直接改配置"的**。所有认真做过的方案都是同一条骨架：

```
模型/用户 → 产出「意图」 → 确定性代码做鉴权 + 校验 + 二次确认 → 执行 → 审计 → 只把结果告诉她
```

四个来源的具体做法：

| 来源 | 关键做法 | 对我们的意义 |
|---|---|---|
| [OWASP AI Agent Security Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/AI_Agent_Security_Cheat_Sheet.html) | **"在 Agent 上下文之外执行鉴权"**：`user_confirmed` 标记不够，执行组件必须自己验证"这次批准属于当前这个主体、属于这一次确切的调用、仍在有效期内、且没被用过"；**检查和消费必须在执行前一步原子完成**；目标或参数一变就得重新批准；**未知工具一律 fail closed** | 直接决定我们的确认协议：`admin_commands` 行 + 原子 `UPDATE ... RETURNING` 单次消费 + 参数哈希绑定 |
| [OWASP LLM06 Excessive Agency](https://genai.owasp.org/llmrisk/llm062025-excessive-agency/) | 按角色细分工具；只读与可写分离；高风险动作强制人工批准；最小权限 | 能力矩阵按角色分，`list` 不需要确认，`add/remove` 需要 |
| [OpenAI Agents SDK HITL](https://openai.github.io/openai-agents-python/human_in_the_loop/) | `needs_approval`（可以是 bool 也可以是策略函数）；参数缺失/畸形时**一律要求人工批准**，不走"猜" | 目标解析出多个候选、或解析失败时，一律回到"问人"，绝不猜 |
| [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts) + [MCP tool annotations](https://modelcontextprotocol.io/) | 破坏性动作在图里 `interrupt` 等人类；`destructiveHint` / `readOnlyHint` 标注风险 | 确认语必须是确定性模板（不能由模型生成），且必须有 TTL |

再看自家踩过的：`ForgetIntentGate`（[forget_intent.py](../../src/nexus/modules/knowledge/application/forget_intent.py)）已经是这套骨架的一个实例——
**意图识别用模型、执行与确认语不用模型、确认判定用闭集短词**。本方案就是把这个已验证的形态复制到准入上，
而不是另起一套。

### 1.1 这套骨架是主流做法吗（2026-11 复核）

逐条对过外部资料，结论：**主干四条全部是主流**，只有一处是我们选的变体。

| 我们的做法 | 主流对应物 | 是否主流 |
|---|---|---|
| 准入判定只在 `handle()` 一个点拦（PEP），策略判定是纯函数（PDP） | OPA / AWS Prescriptive Guidance 的 **PEP–PDP 分离 + 单一收口**；官方明确要求"每个可能改变状态的入口都必须过 PEP" | ✅ 主流（我们只是把 OPA 换成了代码内纯函数，形状相同） |
| 授权在模型之外、批准与执行分离、执行前重新校验、审计在 agent 之外 | [OWASP AI Agent Security](https://cheatsheetseries.owasp.org/cheatsheets/AI_Agent_Security_Cheat_Sheet.html)；Cloud Security Alliance 的 *Confused Deputy* 研究 | ✅ 主流 |
| 多个入口调**同一个用例**，适配器之间不互相 HTTP 调用 | Hexagonal / Ports & Adapters（Cockburn）："all adapters talk directly to the inbound port, never to each other, and never hit localhost over HTTP" | ✅ 主流 |
| IM 当管理面（ChatOps）：身份取平台元数据不取正文、角色存库不硬编码、全量审计、高风险要审批 | Slack 官方 Security best practices + AWS `chatops-slack` 样例（带审批流） | ✅ 主流 |

**唯一不是主流的**：主流 agent 框架（OpenAI Agents SDK / LangGraph / MCP）是"注册 tool → 模型发 tool call → 框架拦截 → 审批 → 执行"；我们把这一步换成了"规则前置筛 + 一次 `json_mode` 抽取"，**不注册 tool**。

- 这一处差异**只影响"意图怎么被读出来"，不影响安全模型**——判权、确认、执行、审计都在模型之外，和主流框架的拦截点位置一致；
- 选它的理由是本项目 `LlmProvider` 没有 tool-calling，而管理员操作一天几条、多一次调用无感，同时少一个"模型手里握着工具"的面；
- **将来随时可以换回主流的形态**：等 Provider 支持 tool schema、命令量上来，把抽取并进同一轮调用即可，`admin_commands` 与执行路径一个字都不用改。

### 1.2 为什么"不给模型加工具"

看起来最自然的做法是给模型注册 `add_whitelist(wxid)` / `remove_whitelist(wxid)` 两个 tool，让它自己调。**不做**，四条理由：

1. `LlmProvider` 只有 `complete()`（[llm.py](../../src/nexus/shared/application/llm.py)），没有 tool-calling 协议；为这一件事加整套工具循环，收益远小于成本；
2. 权限判定的主体必须是**渠道元数据里的 sender**，一旦进了模型上下文，它和"正文里自称是创造者的人"就只隔着一句 prompt 注入；
3. 模型无法自证"我执行了"，却极其擅长说"已经加好了"（本项目已被"鲸鱼宝宝"和"我不吃东西"各教育过一次）；
4. 工具一旦注册，就多出一条**未经确认就能改安全状态**的路径——OWASP 第一条就是别这样。

---

## 10. 可观测

- `/health` 增加 `access: {enabled, owner_bound, allow_count, deny_count, pending_commands}`；
  `owner_bound=false` 是**最该一眼看到**的状态（创造者没绑上，指令永远不生效，而日志里什么都不像坏的）。
- 审计码（`audit_log.action`，闭集）：
  `access_grant_added` / `access_grant_revoked` / `access_role_granted` / `access_role_revoked` /
  `admin_command_proposed` / `admin_command_executed` / `admin_command_cancelled` /
  `admin_command_rejected` / `access_policy_synced`。
- `chat_actions.reason_code` 新增闭集：`access_denied`、`admin_executed`、`admin_confirm_requested`、
  `admin_cancelled`、`admin_rejected:<code>`、`admin_target_ambiguous`。
- 排障两问，各一条 SQL：

```sql
-- 她为什么没理这个人
SELECT kind, reason_code, model_reason, occurred_at
FROM chat_actions WHERE conversation_id = '<wxid>' ORDER BY occurred_at DESC LIMIT 20;

-- 最近十条指令
SELECT status, action, target_chat_id, resolution, requested_at, resolved_at
FROM admin_commands ORDER BY requested_at DESC LIMIT 10;
```

---

## 11. 分期实施

| 期 | 交付 | 验收标准 | 依赖 |
|---|---|---|---|
| **AC-1 ✅** 角色与名单 | `access` 模块 + Alembic 自动生成的 0008 + 启动自愈 seed + `scripts/access_admin.py`（break-glass） | 能力矩阵单测全绿；隔离 PostgreSQL 上 `downgrade -1 → upgrade head` 往返；旧 `NEXUS_CHANNEL_WHITELIST` 只导入一次 | — |
| **AC-2 ✅** 准入闸 | `ProduceResponseHandler` 前置判定 + `access_denied` + health 状态 | `test_access_policy_gate.py` 验证 deny 不调用模型、不产生 outbox 且写入 `chat_actions`；旧路径单测全绿 | AC-1 |
| **AC-3 ✅** 精确指令 | 指令门 + 两步确认 + 原子消费 + 模板回复 + 自锁保护 | `test_access_admin_commands.py` 覆盖闭集、重放与权限；`test_access_command_atomicity.py` 并发确认只执行一次 | AC-1、AC-2 |
| **AC-4 ✅** 策略下发 | `/internal/access/policy` + 通道 `PolicyRefresher` + 有界缓存/回退 | `channels/wechat_desktop/tests/test_policy.py` 覆盖失败回退、etag 不变与缓存到期 | AC-2 |
| **AC-6 ✅** 创造者人格 | `DynamicBlocks.partner` + 诚实规则，不改变稳定前缀 | Prompt 单测通过；79 条 synthetic 案例评估无漏回、误回、超长、截断或模型错误 | AC-1 |
| **AC-5 ✅** 自然语言指令 | 前置筛 + `json_mode` 抽取 + 目标解析/候选 | `test_access_admin_commands.py` 验证模型只提议不执行；写操作仍须确认 | AC-3 |
| **AC-7 ✅** 观测与文档 | 审计查询、health、进度文档与数据库设计同步 | 文档已同步；迁移与 ORM 在隔离库上无漂移 | AC-3 |
| **AC-8 ✅** 打磨 | `/undo`、operator 授予/撤销、策略导入导出；群聊默认策略不变 | 回滚版本冲突受拒绝；导入默认 dry-run，显式 `--apply` 才写库 | AC-5 |

**上线顺序提醒**：AC-3 完成后**不要**单独交给用户用——名单能改、行为不变，比没做更伤人。

---

## 12. 测试计划（写在这里，做的时候照抄）

```text
tests/unit/test_access_domain.py                 能力矩阵、deny 优先、allowlist mode、参数哈希
tests/unit/test_access_service.py                bootstrap、创造者私聊、频率熔断、undo
tests/unit/test_access_admin_commands.py         私聊权限、两步确认、名称消歧、自然语言与重放
tests/unit/test_produce_response.py              准入拒绝先于模型并写 chat_actions
tests/unit/test_internal_api_auth.py       内部 Bearer token 与创造者配置校验
tests/integration/test_access_policy_gate.py 隔离库：deny → 无 outbox + 有 chat_actions
tests/unit/test_access_target_resolution.py       平台与联系人查询结果合并、loopback 查询失败 fail-closed
tests/unit/test_access_admin_cli.py              CLI dry-run、导入/导出与参数解析
tests/unit/test_prompt.py                        角色动态段与稳定前缀
tests/unit/test_eval_reply.py                    过滤评估报告只比较共有用例
tests/integration/test_access_command_atomicity.py 并发确认只执行一次、确认消息重放不重复写库
channels/wechat_desktop/tests/test_policy.py    拉取/缓存/失败沿用/env 回退/etag 不变
channels/wechat_desktop/tests/test_contact_lookup.py 精确字段匹配、重名、Bearer 与租户/实例隔离
```

已在隔离 PostgreSQL 上完成迁移往返与两条 access 集成测试；没有迁移共享开发库或操作真实微信。
单元测试、通道测试、mypy、ruff 与分层契约均通过。

两条项目级注意：

- **给 Port 加方法必须同步所有 fake**（单测用 `cast` 绕过类型检查，mypy 抓不到），加完先跑 `pytest tests/unit`；
- 测试文件名不得跨目录重名（否则 mypy 报 Duplicate module）。

精确指令回复不进 `eval_reply.py`（不调用模型）；AC-5 的意图抽取用 Fake LLM 单测覆盖闭集与误判边界。
AC-6 修改 Prompt 前运行 `uv run python scripts/eval_reply.py --synthetic-only`，并与
`tests/eval/baseline.json` 对比；过滤后只比较两份报告都包含的用例。
`scripts/access_admin.py import <file>` 默认只校验/预览，必须显式传 `--apply` 才写库。

---

## 13. 与现有约定的对照（改之前先读这张表）

| 约定 | 本方案如何遵守 |
|---|---|
| 领域层纯函数 | `decide()` / `EffectiveScope.evaluate()` 不读时钟（`now` 传入）、不查库 |
| 模块只经 `api.py` | conversation 只 import `access.api`；access 不 import conversation |
| `infrastructure` 只被 bootstrap 引用 | 仓储只在 `container.py` 里 new |
| 新增决策路径必须写 `chat_actions` | §6.1 第 1 条、§8 I10 |
| `reason_code` 闭集 | §10 全部是闭集码，模型自由文本进 `model_reason` |
| 契约不改 | 不碰 `contracts/*.schema.json`（消息结构不变，§6.2 是**新的内部接口**，不是跨语言契约） |
| 改表必须改迁移 | ORM 元数据生成 0008；隔离 PostgreSQL 往返验证通过 |
| 给模型的选项写成约束 | §7 的两段都用「必须 / 别」而不是「可以」 |
| 阈值/参数要测 | 指令 TTL、频率熔断、策略轮询周期先给默认值，实测后再调，并写回本文件 |

---

## 15. 以后接 Web 后台 / App：现在就要做对的三件事

结论：**好迁移，但前提是「能力」和「入口」分开**。本方案已经按这个写——微信指令只是
`AccessService` 的一个客户端，Web 后台是另一个客户端，不是两套实现。

| 层 | 现在 | 以后 Web / App | 要改吗 |
|---|---|---|---|
| 领域层 `access/domain` | `Role` / `Capability` / `decide()` / `EffectiveScope` | 同一份 | 不改 |
| 用例层 `access/application/service.py` | `grant / revoke / list / propose / confirm` | 后台调同一批 | **不改（关键）** |
| 入口 | 微信指令门（`conversation/application/admin_commands.py`） | `access/interface/console_http.py` | 新增一个适配器 |

三条「现在不做、以后就要返工」的事：

1. **能力不许写在指令解析器里。** `/allow wxid_x` 的解析只负责从一句话里读出 `(action, target)`，
   真正改库的是 `AccessService.grant()`。反面写法是把"解析 + 校验 + 写库"揉进一个函数，
   以后后台就得复制一遍，两份实现必然分叉——而分叉的权限实现比没有更难查。
2. **`admin_commands` 的 actor 要通用。** 加一列 `actor_type`（`channel_user | console_user`），
   `actor_channel_user_id` 允许为空。现在只写 `channel_user`；以后后台的确认流程复用同一张表、
   同一条原子消费 SQL，不需要第二套"待确认"机制。
3. **角色的主体是 `identity_id`，不是 wxid。** 后台账号和微信 wxid 是两个东西，将来靠 `persons`
   把"同一个人的多个渠道账号 + 后台账号"合并。判定逻辑 `decide(role, capability)` 一个字都不用改，
   只是"谁映射到哪个 identity"多一种来源。

内部 HTTP 的信任边界也要明确：设置 `NEXUS_INTERNAL_API_TOKEN` 后，平台的所有 `/internal/*` 路由都校验共享 Bearer token；
设置 `NEXUS_OWNER_CHANNEL_USER_ID` 时 token 是启动必需项，通道事件和策略轮询都带同一 token。
策略路由在 token 为空时返回 503，不向未认证调用方泄露名单。当前服务仍只绑定 `127.0.0.1`；
改为远程部署前必须启用 HTTPS，不能把 loopback 当作传输加密。
- 通道侧策略是 HTTP 轮询下来的（§6.2），这条边以后能被后台直接复用：后台改完 → 通道 30 秒内生效，
  **不重启、不走微信**。这就是"控制面 / 数据面"分开的红利，别为了省事改成"只能在指令里改"。

迁移顺序建议（等本方案落地并稳定之后）：

```text
① access 模块（本方案）
② /console/* 只读（名单、审计、健康）
③ 写操作复用同一批用例（后台有登录 + 预览，可以单步执行，不必再走"确认短词"）
④ 微信指令降级为快捷入口：能力对等，只是少点两下
```

**不建议现在做**：为 App 提前拆 BFF、提前选前端框架、提前把 `chat_actions` 改成宽表。
后台真正需要的三样东西——PostgreSQL 里的策略、用例层的能力、`audit_log` 的留痕——现在都已在正确的位置上。

### 15.1 关于「做成 webapi，让鲸鱼去调用」

方向对一半。**对的是**"能力必须有边界、边界内只有一份实现"；**错的是**把调用方交给模型。

先看这条链路今天真实的形状——命令本来就已经在平台进程里：

```text
微信消息 ──POST /internal/events──▶ 平台入库
                                    │
auto_reply worker 扫到未决策消息 ────┘
   → 指令门（代码：鉴权 → 解析 → 确认）
   → AccessService（改库）
   → 模板回复 → outbox → 通道发送
```

也就是说，指令被解析和执行时**已经在进程内**，中间没有任何"需要调一下"的东西。
再插一跳 `HTTP 127.0.0.1:8000` 等于让同一台机器请求自己：多一个失败模式、多一份内网 token、
多一条迟早会和进程内路径分叉的代码路径。（通道→平台那一跳是**另一件事**：那是两个进程，
所以 `POST /internal/events` 和 `GET /internal/access/policy` 确实必须是 HTTP。）

| 方案 | 谁执行 | 代价 |
|---|---|---|
| A. 模型调 API | 模型 | 授权变成 prompt 依赖，注入即可提权；模型会谎报"已执行"；重试导致重复执行。**否决** |
| B. 进程内用例 + 薄 HTTP 适配器（**推荐**） | 代码 | 零额外跳；后台/App 以后走 `console_http` 调**同一个**用例 |
| C. 所有入口统一走 HTTP（含平台自己） | 代码 | 协议统一，但为了一台机器维护两套入口的一致性，收益为负 |

一句话：**API 是"门"，不是"实现"**。`AccessService` 是能力；`/console/api/*` 是给人的门，
`/internal/*` 是给机器的门，微信指令只是同一份能力在平台内被触发的一种方式。

迁移成本真正取决于 §15 那三条（能力在用例层、`actor_type` 通用、主体是 `identity_id`），
而不是今天有没有多一个 HTTP 跳。

---
