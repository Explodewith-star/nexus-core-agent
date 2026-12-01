---
name: nexus-verify-change
description: 按 NexusCoreAgent 改动范围选择本地门禁、契约、迁移、隔离集成、Windows 渠道和微信真机验证，记录能支撑交付结论的测试证据。
---

# 验证改动

先识别改动触及的正常入口、数据边界和用户验收条件。开发中用定向用例快速确认行为，收尾用适用的仓库入口验证最终改动。

| 改动范围 | 验证 |
| --- | --- |
| 业务代码、依赖、构建或契约 | 运行 `uv run --locked python scripts/gate.py`。它覆盖格式、Lint、分层、契约漂移、类型与单元和契约测试。 |
| 数据库、Redis、事务或任务恢复 | 按受影响路径补充隔离集成验证。完整平台集成入口为 `uv run --locked python scripts/ci_integration.py`，会创建专用 Docker 数据库和 Redis。对于并发和幂等，验证真实的事务交错。 |
| Alembic 迁移 | 用 `uv run --locked alembic heads` 核对 head。在隔离库按实际升级起点验证迁移，根据回退承诺验证降级和再次升级。 |
| Windows 微信渠道与共享契约 | 参考 [Jenkinsfile](../../../Jenkinsfile) 的渠道选择条件。Windows 上使用 `uv run --locked python scripts/ci_integration.py --channel`。需要证明实际送达和回采时，按验收文档使用获准的测试会话。 |
| Markdown 与技能说明 | 执行 `uv run --locked python scripts/check_doc_links.py` 和 `git diff --check`。校验新增技能的 frontmatter、引用文件和实际路由。 |

直接运行集成测试前确认数据库和 Redis 是本次隔离环境。仓库的 CI 脚本使用临时服务。Docker、Windows 或微信账户缺失时，继续完成可运行的定向验证，并记录原生测试或真机验收的缺口。替代环境的结论限定在实际验证能力内，例如 SQL 语义通过后仍要单列多连接锁竞争。

交付时报告对应提交或工作区、命令、环境、实际结果和待补项。只有同一版本的运行证据才能支持该版本的通过结论。
