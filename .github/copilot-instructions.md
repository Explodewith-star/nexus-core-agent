# 项目约束

全渠道智能会话 Agent 平台。Python 单栈（锁 3.12），PostgreSQL + pgvector + Redis，
分层由工具强制而非口头约定。

**动手前先读：**

| 要了解 | 看这里 |
|---|---|
| 进度、欠账编号、技术债、已完成能力 | [开发进度追踪](docs/全渠道智能会话Agent平台_开发进度追踪.md) —— **唯一进度事实来源** |
| 环境要求、目录结构、环境变量 | [README.md](README.md) |
| 分层规则（9 条契约） | [.importlinter](.importlinter) |
| 表结构与删除语义 | [数据库设计 v1](docs/全渠道智能会话Agent平台_数据库设计_v1.md) |
| 技术选型理由（DR-001~006） | [技术栈决策记录](docs/全渠道智能会话Agent平台_技术栈决策记录.md) |

## 命令

```powershell
uv run python scripts/gate.py --full          # 全量闸门 7 步，含需要 Docker 的集成测试
uv run python scripts/gate.py                 # 同上但不含集成测试
uv run pytest tests/unit tests/contract -q    # 零外部依赖，改代码时先跑这个
uv run pytest -m live tests/integration/test_live_llm.py -v   # 真实 LLM（花钱，不进闸门）
```

一律 `uv run`。系统默认 Python 是 3.14，项目锁 3.12，直接 `python` 会用到错的解释器。

## 架构不变量

- **领域层（`*/domain/`）是纯函数**：不读时钟（`now` 显式传入）、不查库、只抛 `DomainError`。
  需要 IO 的判断放到用例层（例：证据核验在 `application/evidence.py`，不在 `domain/output_policy.py`）。
  这条不是洁癖——领域层可重放是灰度对比和故障回放的前提。
- **生成物禁止手改**：`src/nexus/contracts/`、`alembic/versions/`。改 schema 后跑
  `uv run python scripts/gen_contracts.py`；漂移检查会失败。
- **模块间只经 `modules.X.api` 通信**，不得引用对方 domain/application/infrastructure。
- **`infrastructure` 只能被 `bootstrap` 引用**；`interface` 层需要前置动作（如建会话）时，
  由组合根注入可调用对象，不要 import 仓储。

## 改代码时容易错的地方

- **新增 Port 方法或属性 → 同步更新所有 fake**。单元测试用 `cast(ConversationUnitOfWork, fake)`
  绕过类型检查，mypy 抓不到，只有运行时才 `AttributeError`。加完 Port 先跑一遍
  `pytest tests/unit`，别等集成测试。
- **自引用外键必须 `deferrable=True, initially="DEFERRED"`**。否则 supersede/版本链无法在
  同一事务内完成（`fact_records.superseded_by` 就是因此改的）。
- **新会话首次写消息：先 `conversations.save()` 再 `messages.add()`**。顺序反了直接
  `ForeignKeyViolation`（P1-R2 抓到过）。
- **测试文件名不能跨目录重名**。`tests/unit/x.py` 与 `tests/integration/x.py` 同时存在会让
  mypy 报 "Duplicate module"，且 `pytest` 收集行为不确定。
- **跑集成测试前必须停掉本地平台服务**。服务的 outbox relay 每秒扫 `outbox` 表，与测试的
  `TRUNCATE outbox` 抢同一张表。症状是"单独跑全过、`gate.py` 连跑偶发 1 failed"，很难查。
- **`.importlinter` 必须是纯 ASCII**。import-linter 用系统编码读配置，中文会导致 GBK 解码失败。

## Windows 环境坑

- **中文 stdout 会乱码**，别靠肉眼读 PowerShell 里 Python 的输出做判断。要验中文内容就写文件再读，
  或断言用 `==` 比较而不是打印。
- **不要用 `Get-Content -Raw` + `Set-Content` 批量改源码**。PowerShell 5.1 用系统编码（GBK）读写，
  会把 UTF-8 文件里的中文毁成乱码，并且 `-Encoding utf8` 还会加 BOM（Python 能读，ruff 会报错）。
  批量改文件用编辑工具，或 .NET 的 `WriteAllText` + `UTF8Encoding($false)`。
- **`git commit` 多行信息用 `-F <文件>`**。`-m` 传多行在 PowerShell 下会被折叠，`Out-File -Encoding utf8`
  还会带 BOM（提交信息首字符变成 `﻿`）。写文件时用无 BOM 的 UTF-8。
- **判断工具是否成功看退出码，不要看 stderr 是否为空**。git 把正常信息（`remote: ...`）也输出到
  stderr，PowerShell 会包装成 `NativeCommandError`。

## 提交与文档纪律

- 提交信息带欠账编号：`fix(P4-R4): 证据引用可以伪造` / `feat(P4-R1): ...`。编号来自进度文档。
- 完成一项就更新进度文档：能力清单 + 欠账表格状态 + 变更记录 + 测试基线数字。
- 不要用 `--no-verify` 绕过钩子，不要在 `gate.py` 未通过时提交。
- 没有托管 CI（TD-6：Gitee Go 的 Python 上限 3.9、无 Docker），`gate.py` 是唯一全量防线。

## 不要做

- 不要为了通过测试而改断言或放宽校验——先确认是代码错了还是断言错了。
- 不要把 API Key 写进代码、文档或提交信息（`.env` 已在 `.gitignore`）。
- 不要在**没有明确需求**时改动 `contracts/*.schema.json`，那是跨语言契约，改动会传播到通道适配器。
