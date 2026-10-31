# nexus

全渠道智能会话 Agent 平台。

> 设计文档见 `docs/`，跨语言契约见 `contracts/`。
> **进度与欠账清单见 [`docs/全渠道智能会话Agent平台_开发进度追踪.md`](docs/全渠道智能会话Agent平台_开发进度追踪.md)**。

---

## 环境要求

| 项 | 版本 | 说明 |
|---|---|---|
| uv | ≥ 0.5 | 依赖与 Python 版本管理 |
| Python | 3.12.x | 由 uv 安装，**不要用系统 3.14**（AI 依赖 wheel 覆盖不全） |
| Git | 任意 | — |
| Docker | 可选 | 集成测试需要；也可用于起数据库 |

```powershell
uv python install 3.12
```

---

## 快速开始（不需要数据库）

```powershell
uv sync
uv run python scripts/gen_contracts.py   # 由 contracts/*.schema.json 生成类型
uv run pytest tests/unit tests/contract  # 单元 + 契约测试，零外部依赖
```

---

## 启用数据库（解封集成测试）

### 方式 A：Docker（推荐，pgvector 已内置）

```powershell
copy .env.example .env       # 填入 NEXUS_DEEPSEEK_API_KEY
docker compose up -d
uv run python scripts/wait_for_db.py --upgrade
uv run pytest -m integration
```

### 方式 B：本机原生 PostgreSQL

Windows 安装包：<https://www.postgresql.org/download/windows/>

```powershell
# 安装时端口设为 5433，与 .env.example 保持一致
psql -U nexus -d nexus -c "SELECT version();"
uv run python scripts/wait_for_db.py --upgrade
```

> **注意**：原生安装默认**不含 pgvector**。P1/P4 的集成测试不需要它
> （只用 JSONB / ON CONFLICT / 唯一约束），P5 向量检索才需要。
> 若要用 pgvector，Windows 上需自行编译，建议直接用方式 A。

> **云服务器警告**：4C4G 的 Windows Server 装不上 Docker Desktop（不支持），
> Linux 容器需 WSL2 且轻量实例通常无嵌套虚拟化。详见
> 《技术栈决策记录》DR-003。数据库应跑在本地或 Linux 主机上。

---

## 质量闸门

一条命令跑全部（CI 与本地一致）：

```powershell
uv run ruff format --check
uv run ruff check
uv run python scripts/lint_imports.py
uv run mypy
uv run pytest tests/unit tests/contract
```

> `lint_imports.py` 只是 UTF-8 输出的包装；在 Windows 上直接 `uv run lint-imports`
> 并把输出重定向时，会因 cp936 编码报错并假性失败。

安装提交钩子：

```powershell
uv run pre-commit install
```

**集成测试默认不跑**（需要 Docker）：

```powershell
uv run pytest -m integration
```

---

## 分层规则（由 `.importlinter` 强制）

```text
1. domain 层禁止 import fastapi / sqlalchemy / redis / httpx / pydantic / structlog
2. interface -> application -> domain，依赖只能指向内层
3. infrastructure 只能被 bootstrap 引用
4. 模块之间只能 import modules.X.api，不得引用对方 domain / application / infrastructure
5. shared 不得依赖任何业务模块
```

**验证方式不是"配置写对了"，而是"故意写错会红"**：

```powershell
# 临时在 domain 里加一行后执行，应当失败
uv run lint-imports
```

---

## 目录结构

```text
src/nexus/
├─ shared/           跨模块内核（domain 基类 / application Port / infra 实现）
├─ modules/          限界上下文，每个模块四层 + api.py 作为唯一出口
│  ├─ conversation/
│  └─ identity/
├─ bootstrap/        组合根（api / worker 入口与依赖装配）
└─ contracts/        由 contracts/*.schema.json 生成的类型，禁止手改

tests/
├─ unit/             领域与应用层，零 IO
├─ contract/         Schema 合法性 + 生成物可导入
├─ integration/      需要 Docker，默认跳过
└─ fixtures/         真实形态的事件样本
```

---

## 契约

| 文件 | 方向 |
|---|---|
| `contracts/canonical-event.schema.json` | 渠道适配器 → Agent Core |
| `contracts/canonical-response.schema.json` | Agent Core → 渠道适配器 |
| `contracts/channel-capability.schema.json` | 适配器能力声明 |

修改 Schema 后必须重新生成，否则 CI 的漂移检查失败：

```powershell
uv run python scripts/gen_contracts.py
```

---

## 环境变量

复制为 `.env`（已在 `.gitignore` 中），或直接用系统环境变量：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `NEXUS_APP_ENV` | `local` | local / test / staging / prod |
| `NEXUS_LOG_LEVEL` | `INFO` | 日志级别 |
| `NEXUS_DATABASE_URL` | `postgresql+asyncpg://nexus:nexus@localhost:5432/nexus` | 必须使用 asyncpg |
| `NEXUS_REDIS_URL` | `redis://localhost:6379/0` | — |
| `NEXUS_DEEPSEEK_API_KEY` | 空 | **禁止提交**；缺失时 LLM 调用不可用 |
| `NEXUS_DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | 可指向其他 OpenAI 兼容服务 |
| `NEXUS_LLM_MODEL` | `deepseek-flash` | 需要图片理解时必须用 `deepseek-flash` |
| `NEXUS_AGENT_CHANNEL_USER_ID` | 空 | Agent 在渠道侧的身份（微信填 `self_wxid`）。**留空则不启动自动回复**——没有它无法排除自己发的消息，会自问自答 |
| `NEXUS_AUTO_REPLY_ENABLED` | `true` | 入站消息是否自动触发回复生成（仍受参与策略与预算约束） |
| `NEXUS_AUTO_REPLY_INTERVAL_SECONDS` | `3.0` | 两次回复生成的最小间隔，兼作通道限流的粗闸 |
| `NEXUS_AUTO_REPLY_LOOKBACK_SECONDS` | `300` | 只处理这么久以内到达的消息，作用是启动时不补历史积压 |
| `NEXUS_AUTO_REPLY_THINK_DELAY_MIN_SECONDS` | `4.0` | 看到消息到开始生成的随机等待下限（**风控用，勿调快**） |
| `NEXUS_AUTO_REPLY_THINK_DELAY_MAX_SECONDS` | `18.0` | 同上，上限 |
| `NEXUS_CHANNEL_TYPING_SPEED_CPS` | `4.0` | 模拟打字速度（字/秒）。**风控用，勿调快** |
| `NEXUS_CHANNEL_TYPING_MAX_SECONDS` | `90` | 单条模拟打字等待上限 |
| `NEXUS_CHANNEL_RESTORE_FOREGROUND` | `true` | 发送后还原被 vendor 最小化的遮挡窗口 |
| `NEXUS_AUTO_REPLY_HISTORY_LIMIT` | `12` | Prompt 装配多少条历史消息，`0` 关闭 |
| `NEXUS_AUTO_REPLY_MAX_CHARS` | `400` | 单条回复字数上限 |

> ⚠️ `NEXUS_AGENT_CHANNEL_USER_ID` 为空时 `/health` 会报 `auto_reply_ready: false`，
> 此时只能手工 `POST /internal/replies` 触发生成。把它配上，通道推上来的消息才会自动走
> 「决策 → 生成 → 门禁 → outbox → 通道发送」。

> ⚠️ Windows 需要 `tzdata` 依赖才能使用 `ZoneInfo("Asia/Shanghai")`（已加入依赖）。
> 精简 Linux 镜像同样要确保 tzdata 存在，否则时间戳转换直接抛异常。
