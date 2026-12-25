# Nexus Core Agent

[English](README.md) · 简体中文 · [文档地图](docs/README.md) · [版本发布](https://github.com/Explodewith-star/nexus-core-agent/releases)

Nexus 是一个用 Python 编写的会话 Agent 平台，提供独立的 Windows 微信桌面适配器。核心服务负责判断什么时候接话、如何认人，以及哪些记忆可以在当前对话里提起。

## 先看一个离线演示

在仓库根目录运行以下命令。首次运行时 uv 会安装依赖。演示只使用虚构消息，不需要模型密钥、数据库或微信账号，也不会发送消息。

```shell
uv run --locked python examples/decisions.py
```

![轮次规划选中 Lin 的提问和追问。Lin 的私密记忆只在当天与本人私聊的示例中通过披露检查。](docs/assets/decisions.svg)

- **群聊接话**。Lin 先 @ 了助手，三秒后补充片长要求。规划器建议把两条合在一起回答。默认只记录建议，不改变实际发送行为。
- **记忆披露**。Lin 在私聊里提到的观影计划，不能在群里或对 Bo 复述。第 15 天，即使 Lin 本人在私聊中询问，记忆权重也已低于阈值。跨会话情节记忆默认关闭。

[查看演示源码](examples/decisions.py) · [对照输出与实验步骤（英文）](examples/README.md)

## 消息如何流转

![Windows 微信适配器将消息发给平台，后台任务判断是否回复，经事务发件箱和 Redis Streams 交回适配器。](docs/assets/architecture.svg)

> 设计文档见 [`docs/README.md`](docs/README.md)（文档地图，按"我要做什么"索引），跨语言契约见 `contracts/`。
> **进度与欠账清单见 [`docs/全渠道智能会话Agent平台_开发进度追踪.md`](docs/全渠道智能会话Agent平台_开发进度追踪.md)**。

---

## 环境要求

| 项 | 版本 | 说明 |
|---|---|---|
| uv | ≥ 0.5 | 依赖与 Python 版本管理 |
| Python | 3.12.x | 由 uv 安装，**不要用系统 3.14**（AI 依赖 wheel 覆盖不全） |
| Git | 任意 | — |
| Docker | 可选 | 集成测试需要；也可用于起数据库 |
| Node.js | ≥ 18 | **仅语音转写需要**。微信语音是 SILK v3，ffmpeg 不支持；Python 侧唯一成熟的 `pilk` 是 GPL-3.0 且需 MSVC 编译，所以用 MIT 的 `silk-wasm`（已随通道包内置 wasm，只需 Node 运行时） |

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

> **必须配 `NEXUS_TEST_DATABASE_URL`，否则集成测试全部 skip。**
> 集成测试的 fixture 用 `TRUNCATE ... CASCADE` 清库；在 `tests/conftest.py`
> 加上这道闸门之前，它与真实运行共用 `.env` 里的 `NEXUS_DATABASE_URL`——
> 2026-11-09 因此把真实会话、消息、决策审计整段清空过一次。
>
> 准备一个专用库（一次性）：
>
> ```powershell
> docker exec nexus-postgres psql -U nexus -d postgres -c "CREATE DATABASE nexus_test;"
> # 复制一个指向 nexus_test 的 URL 到 .env：
> # NEXUS_TEST_DATABASE_URL=postgresql+asyncpg://nexus:...@localhost:5432/nexus_test
> $env:NEXUS_DATABASE_URL=(读取 .env 的 NEXUS_TEST_DATABASE_URL); uv run alembic upgrade head
> ```

### 历史数据修复（误清库之后）

```powershell
# 1) 通道 venv：从微信本地库导出（只读，不联网、不读媒体）
cd channels/wechat_desktop
uv run python scripts/export_history.py --days 30 --out C:/tmp/history.jsonl

# 2) 平台 venv：写回平台库（幂等，可 --dry-run）
cd ../..
uv run python scripts/backfill_messages.py --file C:/tmp/history.jsonl --dry-run
uv run python scripts/backfill_messages.py --file C:/tmp/history.jsonl
```

`message_id` 规则是 `{chat_id}:{local_id}`，所以补写后 `embeddings` 里还活着的
向量会按 `object_id` 自动复活，**不需要重新花钱嵌入**；`memory_candidates` /
`fact_records` 的来源链也会接回去。脚本会同时写 `chat_actions`
（`reason_code=history_backfill`），否则历史消息会被自动回复当成新消息反复回复。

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
│  ├─ identity/
│  └─ access/          角色、名单、准入判定与管理命令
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

### 跨会话情节记忆

先 `uv run alembic upgrade head`，再配置 `NEXUS_EPISODE_MEMORY_ENABLED=true` 并重启平台。
稳定画像与一次性的生活经历分开；普通低风险经历可在相关话题中公开，
敏感/保密/未知内容只在本人的私聊召回。新能力不修改白名单或微信发送节奏。
具体来源、淡忘、遗忘及验收边界见[情节记忆 P5-R7](docs/20-会话能力/全渠道智能会话Agent平台_情节记忆与情境披露_P5-R7.md)。

### 静态图片理解

`NEXUS_VISION_ENABLED=true` 可启用普通图片／截图／静态梗图理解和文字回复，
默认关闭，平台与通道共用该开关。要求 `deepseek-flash`、内部token、创造者与Agent渠道身份、
陈述核验已启用，以及本机图片与缓存密钥可用。启用意味着授权范围图片可传给模型服务。
图片临时存Redis，默认一小时失效，单次最多三张；不会自动拉原图、扫描密钥或真实发图。
本次仅离线和合成图片验证，不自动修改真实配置或启动微信服务。
范围、限制和验收步骤见[图片理解 P3-R2](docs/20-会话能力/全渠道智能会话Agent平台_图片理解与文字接话_P3-R2.md)。

### 动图、语音、引用与表情

除了静态图片，她现在还能看懂/听懂更多东西，全部**默认关闭**、只在白名单会话里做，
任何一步失败都退回占位（不影响文字链路）：

| 能力 | 开关 | 说明 |
|---|---|---|
| 动图多帧 | `NEXUS_VISION_ENABLED` | 先解全片再等距采样（3 帧）。微信把动图放在 `.dat`，静态副本反而可能只有一帧 |
| 视频封面 | 同上 | 只读明文 `_thumb.jpg`，不需要媒体密钥；封面会标注「只看得到这一幕」 |
| 语音转写 | `NEXUS_VOICE_ASR_ENABLED` | SILK → WAV（内置 `silk-wasm`，MIT）→ 硅基流动 ASR。**需要 Node ≥ 18**；音频会发给第三方 ASR |
| 引用内容 | 同上两个 | 引用表情按 md5 定位、引用图片按 svrid 反查本地行（文件名不是正文里的 md5）、引用语音补转写 |
| 她发表情 | `NEXUS_CHANNEL_STICKER_SEND_ENABLED` + `NEXUS_STICKER_CATALOG_FILE` | 见下 |

**出站表情**分两步：

```powershell
# 1. 一次性生成表情目录标签（本机私有，写到 .state/，不进仓库；收藏变了要重跑）
cd channels/wechat_desktop
uv run python scripts/describe_stickers.py --out ../../.state/sticker_labels.json
```

2. 平台侧 `NEXUS_STICKER_CATALOG_FILE` 把目录喂进回复 Prompt（她自己挑，不是随机挑），
   通道侧 `NEXUS_CHANNEL_STICKER_CATALOG_FILE` 构建可发目录。

面板不在 UIA 树里，只能截图 + 坐标点击，点错一格就是把别的表情发出去且撤不回来。
所以默认 `NEXUS_CHANNEL_STICKER_DRY_RUN=true`：面板照开、匹配照样算，**只是不点**，
日志会写「本会点击 cell=(r,c) score=… margin=…」。确认格子无误后再改 `false`。

入站行为见[媒体入站规范](docs/20-会话能力/全渠道智能会话Agent平台_图片理解与文字接话_P3-R2.md)。原始样本及 §37–45 见 [媒体验证记录](docs/40-验证记录/图片识别与原生收藏表情实施方案_P3-R2（记录）.md)，收藏行为见 [表情 V2.0](docs/20-会话能力/图片标签识别与发送V2.0升级.md)。

### 可信身份与微信社交学习

迁移到最新版本后，`NEXUS_SOCIAL_MEMORY_ENABLED=true` 启用来源称呼与送达确认关系。
私聊称呼默认不进入群聊，群内称呼只用于原群；本人可明确要求使用或停止。
`NEXUS_DEVELOPER_PUBLIC=true` 允许相关群聊承认已核验的应用开发者身份，不公开私聊或管理权限。
开发者身份不等于基础模型训练者，也不自动产生亲密关系或新增权限。
按原方式启动平台和通道即可，不需额外模式；未来跨平台身份绑定/B站未实现。
详见[微信社交学习 W6-R1](docs/20-会话能力/全渠道智能会话Agent平台_可信身份与微信社交学习_W6-R1.md)。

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
| `NEXUS_OWNER_CHANNEL_USER_ID` | 空 | 创造者 wxid；仅从环境变量绑定，不能通过聊天命令变更 |
| `NEXUS_INTERNAL_API_TOKEN` | 空 | 平台与通道共享的 32+ 字符 Bearer token；设置创造者后必填，保护 `/internal/*` |
| `NEXUS_ADMIN_NL_ENABLED` | `true` | 是否启用授权私聊中的自然语言管理命令；精确命令不受此开关影响 |
| `NEXUS_ADMIN_CONFIRMATION_TTL_SECONDS` | `600` | 名单/角色写操作的确认有效期 |
| `NEXUS_CHANNEL_WHITELIST` | 空 | 逗号分隔 chat_id；首次启用 access 时仅导入一次，之后数据库是权威来源 |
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

> ⚠️ 启用微信管理命令时，同时配置 `NEXUS_OWNER_CHANNEL_USER_ID` 与 `NEXUS_INTERNAL_API_TOKEN`；
> 两个进程从同一份 `.env` 读取 token。启动时需先运行 `uv run alembic upgrade head`。
> 内部服务目前应保持绑定 `127.0.0.1`；改为远程部署前还必须启用 HTTPS。

## 访问策略管理

创造者私聊可发送 `/allow <wxid或名称>`、`/deny <wxid或群ID>`、
`/allow-remove <wxid或名称>`、`/deny-remove <wxid或群ID>` 和 `/scope`。
所有写命令都会先展示目标与影响，回复“确认”后才在同一事务中修改数据库；
通道策略会定期同步。昵称和微信号只做本机联系人库精确匹配（loopback 8001、Bearer 认证），
不做模糊搜索或全量通讯录同步；未找到或重名时不会猜，会要求补充信息。

本机 break-glass 工具：

```powershell
uv run python scripts/access_admin.py scope
uv run python scripts/access_admin.py export .\access-policy.json
uv run python scripts/access_admin.py import .\access-policy.json          # 仅校验
uv run python scripts/access_admin.py import .\access-policy.json --apply  # 确认后写库
```

> ⚠️ Windows 需要 `tzdata` 依赖才能使用 `ZoneInfo("Asia/Shanghai")`（已加入依赖）。
> 精简 Linux 镜像同样要确保 tzdata 存在，否则时间戳转换直接抛异常。
